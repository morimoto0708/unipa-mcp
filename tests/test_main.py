"""The commands, as the Administrator runs them."""

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx2
import pytest
from fake_portal import BASE_URL, PASSWORD, USER_ID, FakeNotice, FakePortal
from support import Desk

from notices_mcp.__main__ import main
from notices_mcp.models import AlertCode
from notices_mcp.service import ListQuery, PortalStatus

TOKEN = "marker-token-" + "t" * 32


def environment(directory: Path) -> dict[str, str]:
    """Valid settings with secret files, and an archive in `directory`/data."""
    (directory / "data").mkdir()
    env = {"PORTAL_BASE_URL": BASE_URL, "ARCHIVE_DIR": str(directory / "data")}
    for name, value in (
        ("PORTAL_USER_ID_FILE", USER_ID),
        ("PORTAL_PASSWORD_FILE", PASSWORD),
        ("MCP_TOKEN_FILE", TOKEN),
    ):
        path = directory / name.lower()
        path.write_text(f"{value}\n")
        env[name] = str(path)
    return env


def use(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize("command", ["serve", "clear-login-stop"])
def test_invalid_settings_end_with_a_clear_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    use(monkeypatch, environment(tmp_path) | {"PORTAL_BASE_URL": "", "REQUESTS_PER_HOUR": "3"})
    (tmp_path / "mcp_token_file").write_text("marker-short")
    assert main([command]) == 2
    message = capsys.readouterr().err
    for name in ("PORTAL_BASE_URL", "REQUESTS_PER_HOUR", "MCP_TOKEN_FILE"):
        assert name in message
    assert "marker" not in message
    assert list((tmp_path / "data").iterdir()) == []


def test_an_archive_that_cannot_be_opened_ends_with_a_clear_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    use(monkeypatch, environment(tmp_path))
    (tmp_path / "data" / "archive.db").write_bytes(b"this is not a database" * 100)
    assert main(["serve"]) == 1
    assert "archive" in capsys.readouterr().err


def test_clearing_the_stop_lets_a_running_server_log_in_on_its_next_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    use(monkeypatch, environment(tmp_path))
    portal = FakePortal([FakeNotice("a")])
    portal.password = "changed-on-the-portal"

    async def scenario(desk: Desk) -> None:
        await desk.service.list_notices(ListQuery())
        assert [alert.code for alert in desk.service.alerts()] == [AlertCode.LOGIN_STOPPED]
        portal.password = PASSWORD
        copy = tmp_path / "data" / "cache" / "download"
        copy.write_text("of the running server")
        assert main(["clear-login-stop"]) == 0
        assert "cleared" in capsys.readouterr().out
        assert copy.exists()
        assert desk.service.alerts() == []
        listed = await desk.service.list_notices(ListQuery())
        assert listed.portal.status is PortalStatus.CURRENT
        assert main(["clear-login-stop"]) == 0
        assert "not stopped" in capsys.readouterr().out

    Desk(tmp_path / "data", portal).run(scenario)


def test_the_server_starts_from_the_command_line_and_stops_on_a_signal(tmp_path: Path) -> None:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = str(free.getsockname()[1])
    command = [sys.executable, "-m", "notices_mcp", "serve", "--port", port]
    with subprocess.Popen(  # noqa: S603
        command, env=os.environ | environment(tmp_path), stdout=subprocess.PIPE, text=True
    ) as server:
        try:
            address = f"http://127.0.0.1:{port}"
            deadline = time.monotonic() + 20
            while True:
                try:
                    health = httpx2.get(f"{address}/healthz")
                    break
                except httpx2.TransportError:
                    assert server.poll() is None
                    assert time.monotonic() < deadline
                    time.sleep(0.05)
            assert health.json() == {"status": "ok"}
            assert httpx2.post(f"{address}/mcp?marker=1").status_code == 401
            server.send_signal(signal.SIGTERM)
            output, _ = server.communicate(timeout=20)
        finally:
            server.kill()
    assert server.returncode == 0
    assert f"port {port}" in output
    assert "marker" not in output
    assert "stopped" in output
