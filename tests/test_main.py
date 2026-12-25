"""The commands, as the Administrator runs them."""

import asyncio
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import override

import httpx2
import pytest
import uvicorn
from fake_portal import BASE_URL, PASSWORD, USER_ID, FakeNotice, FakePortal
from starlette.types import Receive, Scope, Send
from support import Desk

from notices_mcp.__main__ import Server, main
from notices_mcp.app import App
from notices_mcp.models import AlertCode
from notices_mcp.service import ListQuery, PortalStatus

TOKEN = "marker-token-" + "t" * 32


def environment(directory: Path) -> dict[str, str]:
    """Valid settings, with the archive in `directory`/data and the token in `directory`/config."""
    (directory / "data").mkdir()
    (directory / "config").mkdir()
    (directory / "config" / "mcp_token").write_text(f"{TOKEN}\n")
    return {
        "PORTAL_BASE_URL": BASE_URL,
        "PORTAL_USER_ID": USER_ID,
        "PORTAL_PASSWORD": PASSWORD,
        "ARCHIVE_DIR": str(directory / "data"),
        "CONFIG_DIR": str(directory / "config"),
    }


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
    (tmp_path / "config" / "mcp_token").write_text("marker-short")
    assert main([command]) == 2
    message = capsys.readouterr().err
    for name in ("PORTAL_BASE_URL", "REQUESTS_PER_HOUR", "MCP_TOKEN"):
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


def test_a_first_start_tells_what_it_created_but_not_the_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    use(monkeypatch, environment(tmp_path) | {"PORTAL_PASSWORD": ""})
    (tmp_path / "config" / "mcp_token").unlink()
    assert main(["serve"]) == 2  # the files are there before the settings are complete
    output = capsys.readouterr()
    token = (tmp_path / "config" / "mcp_token").read_text().strip()
    assert "mcp_token" in output.out
    assert "config.toml" in output.out
    assert "PORTAL_PASSWORD" in output.err
    assert token not in output.out + output.err


def test_missing_directories_end_with_a_clear_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    use(monkeypatch, environment(tmp_path) | {"CONFIG_DIR": str(tmp_path / "missing")})
    assert main(["serve"]) == 1
    assert "configuration" in capsys.readouterr().err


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
        message = capsys.readouterr().out
        assert "No login stop is stored" in message
        assert "restart the server" in message

    Desk(tmp_path / "data", portal).run(scenario)


def test_the_server_starts_from_the_command_line_and_stops_on_a_signal(tmp_path: Path) -> None:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = str(free.getsockname()[1])
    command = [sys.executable, "-m", "notices_mcp", "serve", "--port", port]
    with subprocess.Popen(  # noqa: S603
        command,
        env=os.environ | environment(tmp_path),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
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


def test_a_stop_cuts_off_downloads_before_the_open_requests_are_waited_for(tmp_path: Path) -> None:
    """The time for open requests alone would not be used to make notices unread again."""
    stopped: list[bool] = []

    class Stoppable(App):
        @override
        def stop(self) -> None:
            stopped.append(any(not task.done() for task in server.server_state.tasks))
            release.set()
            super().stop()

    async def endless(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
            return
        server.should_exit = True
        await release.wait()
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body"})

    release = asyncio.Event()
    calls: list[str] = []
    app = Stoppable(endless, "", lambda: calls.append("stop"))
    server = Server(uvicorn.Config(app, port=0, lifespan="on", log_config=None))

    async def scenario() -> None:
        running = asyncio.create_task(server.serve())
        while not server.started:  # noqa: ASYNC110 - uvicorn has no event for it
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        async with asyncio.timeout(10), httpx2.AsyncClient() as client:
            assert (await client.get(f"http://127.0.0.1:{port}/")).status_code == 204
            await running

    asyncio.run(scenario())
    assert (stopped, calls) == ([True], ["stop"])
