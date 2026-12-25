from pathlib import Path

import pytest

from notices_mcp.config import Settings, SettingsError, load_settings

SECRETS = {
    "PORTAL_USER_ID_FILE": "marker-user",
    "PORTAL_PASSWORD_FILE": "marker-password",
    "MCP_TOKEN_FILE": "marker-token-0123456789-0123456789",
}


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    values = {
        "PORTAL_BASE_URL": "https://portal.example/uprx/",
        "ARCHIVE_DIR": str(tmp_path / "archive"),
    }
    (tmp_path / "archive").mkdir()
    for name, secret in SECRETS.items():
        path = tmp_path / name.lower()
        path.write_text(secret + "\n")
        values[name] = str(path)
    return values


def test_defaults_match_the_specification(env: dict[str, str]) -> None:
    settings = load_settings(env)
    assert settings.call_interval_seconds == 10
    assert settings.request_interval_seconds == 1
    assert settings.requests_per_hour == 200
    assert settings.response_time_seconds == 60
    assert settings.max_text_chars == 100_000
    assert settings.max_binary_bytes == 5_000_000
    assert settings.max_archive_file_bytes == 0
    assert settings.archive_limit_mb == 1000
    assert settings.spool_limit_mb == 128
    assert settings.public_host == ""


def test_secrets_are_read_from_files_without_the_line_break(env: dict[str, str]) -> None:
    settings = load_settings(env)
    assert settings.portal_user_id.get_secret_value() == "marker-user"
    assert settings.portal_password.get_secret_value() == "marker-password"
    assert settings.mcp_token.get_secret_value() == SECRETS["MCP_TOKEN_FILE"]


def test_secret_files_default_to_the_compose_location() -> None:
    assert Settings.secret_files({}) == {
        "PORTAL_USER_ID_FILE": Path("/run/secrets/portal_user_id"),
        "PORTAL_PASSWORD_FILE": Path("/run/secrets/portal_password"),
        "MCP_TOKEN_FILE": Path("/run/secrets/mcp_token"),
    }


def test_secrets_are_hidden_when_settings_are_printed(env: dict[str, str]) -> None:
    assert "marker" not in repr(load_settings(env))


def test_every_setting_can_be_changed(env: dict[str, str]) -> None:
    settings = load_settings(
        env
        | {
            "PUBLIC_HOST": "notices.example",
            "PUBLIC_PATH": "/apps/notices-1",
            "CALL_INTERVAL_SECONDS": "20",
            "REQUEST_INTERVAL_SECONDS": "2.5",
            "REQUESTS_PER_HOUR": "50",
            "RESPONSE_TIME_SECONDS": "120",
            "MAX_TEXT_CHARS": "20000",
            "MAX_BINARY_BYTES": "100",
            "MAX_ARCHIVE_FILE_BYTES": "1000",
            "ARCHIVE_LIMIT_MB": "5",
            "SPOOL_LIMIT_MB": "6",
        }
    )
    assert settings.public_host == "notices.example"
    assert settings.public_path == "/apps/notices-1"
    assert settings.request_interval_seconds == 2.5
    assert settings.requests_per_hour == 50
    assert settings.max_archive_file_bytes == 1000


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PORTAL_BASE_URL", None),
        ("PORTAL_BASE_URL", "http://portal.example/uprx/"),
        ("PORTAL_BASE_URL", "https://portal.example/uprx"),
        ("PORTAL_BASE_URL", "https://marker-user:marker-password@portal.example/uprx/"),
        ("PORTAL_BASE_URL", "https://portal.example/uprx/?a=marker"),
        ("PORTAL_BASE_URL", "https://marker-user:marker\u2100@portal.example/uprx/"),
        ("PORTAL_BASE_URL", "https://portal.example:marker/uprx/"),
        ("PORTAL_BASE_URL", "https://[marker/uprx/"),
        ("PUBLIC_HOST", "https://notices.example"),
        ("PUBLIC_PATH", "notices"),
        ("PUBLIC_PATH", "/"),
        ("PUBLIC_PATH", "/notices/"),
        ("PUBLIC_PATH", "/a//b"),
        ("PUBLIC_PATH", "/../a"),
        ("PUBLIC_PATH", "/a?b"),
        ("ARCHIVE_DIR", "/does/not/exist"),
        ("CALL_INTERVAL_SECONDS", "-1"),
        ("CALL_INTERVAL_SECONDS", "marker"),
        ("REQUEST_INTERVAL_SECONDS", "nan"),
        ("REQUESTS_PER_HOUR", "29"),
        ("RESPONSE_TIME_SECONDS", "29"),
        ("RESPONSE_TIME_SECONDS", "231"),
        ("MAX_TEXT_CHARS", "9999"),
        ("MAX_BINARY_BYTES", "0"),
        ("MAX_ARCHIVE_FILE_BYTES", "-1"),
        ("ARCHIVE_LIMIT_MB", "0"),
        ("SPOOL_LIMIT_MB", "0"),
        ("PORTAL_USER_ID_FILE", "/does/not/exist"),
        ("PORTAL_PASSWORD_FILE", "/does/not/exist"),
        ("MCP_TOKEN_FILE", "/does/not/exist"),
    ],
)
def test_an_invalid_setting_is_named_without_its_value(
    env: dict[str, str], name: str, value: str | None
) -> None:
    if value is None:
        del env[name]
    else:
        env[name] = value
    with pytest.raises(SettingsError) as caught:
        load_settings(env)
    message = str(caught.value)
    assert name in message
    assert "marker" not in message
    assert caught.value.__context__ is None  # the original error could carry the value


@pytest.mark.parametrize(
    ("name", "content"),
    [("PORTAL_PASSWORD_FILE", "\n"), ("MCP_TOKEN_FILE", "marker-short")],
)
def test_an_unusable_secret_is_named_without_its_value(
    env: dict[str, str], name: str, content: str
) -> None:
    Path(env[name]).write_text(content)
    with pytest.raises(SettingsError) as caught:
        load_settings(env)
    assert name in str(caught.value)
    assert "marker" not in str(caught.value)


def test_a_secret_that_is_not_text_is_named_without_its_value(env: dict[str, str]) -> None:
    Path(env["PORTAL_PASSWORD_FILE"]).write_bytes(b"marker\xff")
    with pytest.raises(SettingsError, match="PORTAL_PASSWORD_FILE"):
        load_settings(env)


def test_all_problems_are_reported_together(env: dict[str, str]) -> None:
    env |= {"REQUESTS_PER_HOUR": "0", "MCP_TOKEN_FILE": "/does/not/exist"}
    del env["PORTAL_BASE_URL"]
    with pytest.raises(SettingsError) as caught:
        load_settings(env)
    assert all(
        name in str(caught.value)
        for name in ("PORTAL_BASE_URL", "REQUESTS_PER_HOUR", "MCP_TOKEN_FILE")
    )
