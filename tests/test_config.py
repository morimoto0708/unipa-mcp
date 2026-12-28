from pathlib import Path

import pytest

from notices_mcp.config import FILE_SETTINGS, SettingsError, load_settings

TOKEN = "marker-token-0123456789-0123456789"


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    (tmp_path / "archive").mkdir()
    (tmp_path / "mcp_token").write_text(TOKEN + "\n")
    return {
        "PORTAL_BASE_URL": "https://portal.example/uprx/",
        "PORTAL_USER_ID": "marker-user",
        "PORTAL_PASSWORD": "marker-password",
        "ARCHIVE_DIR": str(tmp_path / "archive"),
        "CONFIG_DIR": str(tmp_path),
    }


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


def test_the_credentials_come_from_the_environment_and_the_token_from_its_file(
    env: dict[str, str],
) -> None:
    settings = load_settings(env)
    assert settings.portal_user_id.get_secret_value() == "marker-user"
    assert settings.portal_password.get_secret_value() == "marker-password"
    assert settings.mcp_token.get_secret_value() == TOKEN


def test_a_password_is_taken_as_it_is(env: dict[str, str]) -> None:
    password = " $a${b}#'\"\\ä "
    assert load_settings(
        env | {"PORTAL_PASSWORD": password}
    ).portal_password.get_secret_value() == (password)


def test_the_file_gives_settings_and_the_environment_goes_first(
    env: dict[str, str], tmp_path: Path
) -> None:
    (tmp_path / "config.toml").write_text(
        'PUBLIC_HOST = "notices.example"\nREQUESTS_PER_HOUR = 50\nREQUEST_INTERVAL_SECONDS = 2.5\n'
    )
    settings = load_settings(env | {"REQUESTS_PER_HOUR": "60", "PUBLIC_HOST": ""})
    assert settings.public_host == "notices.example"  # an empty variable counts as not set
    assert settings.requests_per_hour == 60
    assert settings.request_interval_seconds == 2.5


@pytest.mark.parametrize(
    ("content", "named"),
    [
        ("REQUESTS_PER_HOUR = 29", "REQUESTS_PER_HOUR"),
        ('REQUESTS_PER_HOUR = "marker"', "REQUESTS_PER_HOUR"),
        ("[REQUESTS_PER_HOUR]\nmarker = 1", "REQUESTS_PER_HOUR"),
        ("CALL_INTERVAL_SECONDS = false", "CALL_INTERVAL_SECONDS"),
        ("REQUEST_PER_HOUR = 100", "REQUEST_PER_HOUR"),
        ("requests_per_hour = 100", "requests_per_hour"),
        ('PORTAL_PASSWORD = "marker"', "PORTAL_PASSWORD"),
        ('ARCHIVE_DIR = "/marker"', "ARCHIVE_DIR"),
        ("\nREQUESTS_PER_HOUR = marker", "line 2"),
        ("PUBLIC_HOST = 'marker", "config.toml"),
        (b"PUBLIC_HOST = 'marker\xff'", "config.toml"),
    ],
)
def test_a_mistake_in_the_file_is_named_without_its_value(
    env: dict[str, str], tmp_path: Path, content: str | bytes, named: str
) -> None:
    data = content if isinstance(content, bytes) else content.encode()
    (tmp_path / "config.toml").write_bytes(data)
    with pytest.raises(SettingsError) as caught:
        load_settings(env)
    assert named in str(caught.value)
    assert "marker" not in str(caught.value)
    assert caught.value.__context__ is None


def test_nothing_that_belongs_into_the_environment_is_a_setting_of_the_file() -> None:
    assert not {name for name in FILE_SETTINGS if name.startswith(("PORTAL_", "MCP_"))}
    assert "ARCHIVE_DIR" not in FILE_SETTINGS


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
        ("PORTAL_USER_ID", None),
        ("PORTAL_PASSWORD", None),
        ("PORTAL_PASSWORD", ""),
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


@pytest.mark.parametrize("content", [None, b"\n", b"marker-short", b"marker\xff" * 9])
def test_an_unusable_token_is_named_without_its_value(
    env: dict[str, str], tmp_path: Path, content: bytes | None
) -> None:
    if content is None:
        (tmp_path / "mcp_token").unlink()
    else:
        (tmp_path / "mcp_token").write_bytes(content)
    with pytest.raises(SettingsError) as caught:
        load_settings(env)
    assert str(caught.value).count("MCP_TOKEN") == 1
    assert "marker" not in str(caught.value)


def test_all_problems_are_reported_together(env: dict[str, str], tmp_path: Path) -> None:
    env |= {"REQUESTS_PER_HOUR": "0"}
    del env["PORTAL_BASE_URL"]
    (tmp_path / "mcp_token").unlink()
    (tmp_path / "config.toml").write_text("UNKNOWN = 1")
    with pytest.raises(SettingsError) as caught:
        load_settings(env)
    names = ("PORTAL_BASE_URL", "REQUESTS_PER_HOUR", "MCP_TOKEN", "UNKNOWN")
    assert all(name in str(caught.value) for name in names)


@pytest.mark.parametrize(
    ("changed", "fits"),
    [
        ({"RESPONSE_TIME_SECONDS": "30"}, True),
        ({"REQUEST_INTERVAL_SECONDS": "2.5"}, True),
        ({"REQUEST_INTERVAL_SECONDS": "3"}, False),
        ({"REQUEST_INTERVAL_SECONDS": "3", "RESPONSE_TIME_SECONDS": "70"}, True),
        ({"CALL_INTERVAL_SECONDS": "50"}, False),
        ({"CALL_INTERVAL_SECONDS": "55", "REQUEST_INTERVAL_SECONDS": "0"}, False),
    ],
)
def test_intervals_that_leave_no_time_to_fetch_a_notice_are_refused(
    env: dict[str, str], changed: dict[str, str], fits: bool
) -> None:
    if fits:
        load_settings(env | changed)
        return
    with pytest.raises(SettingsError) as caught:
        load_settings(env | changed)
    for name in ("RESPONSE_TIME_SECONDS", "CALL_INTERVAL_SECONDS", "REQUEST_INTERVAL_SECONDS"):
        assert name in str(caught.value)
