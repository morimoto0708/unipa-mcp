"""The whole server behind its HTTP interface, in front of the fake portal."""

import asyncio
import io
import json
import logging
import warnings
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fake_portal import BASE_URL, PASSWORD, USER_ID, FakeNotice, FakePortal
from pydantic import SecretStr
from starlette.types import ASGIApp, Message
from support import FakeClock, before_request, opened

from notices_mcp.app import LogFormatter, configure_logging, create_app, open_archive
from notices_mcp.config import Settings
from notices_mcp.models import Clock

TOKEN = "marker-token-" + "t" * 32
AUTHORIZED = {"Authorization": f"Bearer {TOKEN}"}


def settings(directory: Path, **changes: Any) -> Settings:
    values: dict[str, Any] = {
        "portal_base_url": BASE_URL,
        "portal_user_id": SecretStr(USER_ID),
        "portal_password": SecretStr(PASSWORD),
        "mcp_token": SecretStr(TOKEN),
        "public_host": "notices.example",
        "archive_dir": directory,
    }
    return Settings(**values | changes)


@asynccontextmanager
async def running(app: ASGIApp) -> AsyncGenerator[None]:
    """Start and stop the app as uvicorn does."""
    to_app, from_app = asyncio.Queue[Message](), asyncio.Queue[Message]()
    task = asyncio.ensure_future(
        app({"type": "lifespan", "asgi": {"version": "3.0"}}, to_app.get, from_app.put)
    )
    await to_app.put({"type": "lifespan.startup"})
    assert (await from_app.get())["type"] == "lifespan.startup.complete"
    yield
    await to_app.put({"type": "lifespan.shutdown"})
    assert (await from_app.get())["type"] == "lifespan.shutdown.complete"
    await task


def serve(
    directory: Path,
    portal: FakePortal,
    scenario: Callable[[httpx2.AsyncClient], Awaitable[None]],
    clock: Clock | None = None,
    **changes: Any,
) -> None:
    async def main() -> None:
        chosen = settings(directory, **changes)
        now = clock or FakeClock()
        with open_archive(chosen, now) as archive:
            app = create_app(chosen, archive, clock=now, transport=portal.transport())
            client = httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app), base_url="http://127.0.0.1:8000"
            )
            async with asyncio.timeout(10), running(app), client:
                await scenario(client)

    asyncio.run(main())


async def call(
    client: httpx2.AsyncClient,
    tool: str = "list_notices",
    arguments: dict[str, Any] | None = None,
    *,
    path: str = "/mcp",
    headers: Mapping[str, Any] = AUTHORIZED,
    repeat: int = 1,
) -> httpx2.Response:
    """What a client of the version 2025-11-25 sends."""
    return await client.post(
        path,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments or {}},
        },
        headers=[
            ("Accept", "application/json, text/event-stream"),
            ("MCP-Protocol-Version", "2025-11-25"),
            *[*headers.items()] * repeat,
        ],
    )


# --- Access --------------------------------------------------------------------------------


def test_a_valid_token_opens_the_tools(tmp_path: Path) -> None:
    async def scenario(client: httpx2.AsyncClient) -> None:
        for headers in (AUTHORIZED, {"authorization": f"bearer {TOKEN}"}):
            response = await call(client, headers=headers)
            assert response.status_code == 200
            assert "a title" in response.json()["result"]["content"][1]["text"]

    serve(tmp_path, FakePortal([FakeNotice("a title")]), scenario)


@pytest.mark.parametrize(
    ("path", "headers"),
    [
        ("/mcp", {}),
        ("/mcp", {"Authorization": "Bearer "}),
        ("/mcp", {"Authorization": f"Bearer {TOKEN}x"}),
        ("/mcp", {"Authorization": f"Bearer {TOKEN[:-1]}"}),
        ("/mcp", {"Authorization": f"Basic {TOKEN}"}),
        ("/mcp", {"Authorization": TOKEN}),
        ("/mcp", {"Authorization": "Bearer ünknown".encode()}),
        ("/mcp", {"X-Api-Key": TOKEN}),
        (f"/mcp?token={TOKEN}", {}),
        (f"/mcp?access_token={TOKEN}", {}),
        (f"/mcp/{TOKEN}", {}),
        ("/", {}),
        ("/healthz/../mcp", {}),
    ],
)
def test_without_a_valid_token_nothing_happens(
    tmp_path: Path, path: str, headers: dict[str, Any]
) -> None:
    portal = FakePortal([FakeNotice("a title")])

    async def scenario(client: httpx2.AsyncClient) -> None:
        response = await call(client, path=path, headers=headers)
        assert response.status_code == 401
        assert response.json() == {"error": "unauthorized"}
        assert TOKEN not in str(response.headers)

    serve(tmp_path, portal, scenario)
    assert portal.requests == []


def test_two_tokens_are_as_bad_as_none(tmp_path: Path) -> None:
    async def scenario(client: httpx2.AsyncClient) -> None:
        assert (await call(client, repeat=2)).status_code == 401

    serve(tmp_path, FakePortal(), scenario)


def test_only_known_host_names_are_accepted(tmp_path: Path) -> None:
    async def scenario(client: httpx2.AsyncClient) -> None:
        for host, status in (
            ("notices.example", 200),
            ("notices.example:443", 200),
            ("localhost:8765", 200),
            ("other.example", 421),
        ):
            response = await call(client, headers=AUTHORIZED | {"Host": host})
            assert (host, response.status_code) == (host, status)

    serve(tmp_path, FakePortal(), scenario)


def test_the_health_check_needs_no_token_and_tells_nothing(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a title")])

    async def scenario(client: httpx2.AsyncClient) -> None:
        response = await client.get("/healthz")
        assert (response.status_code, response.json()) == (200, {"status": "ok"})
        assert (await client.post("/healthz")).status_code == 401

    serve(tmp_path, portal, scenario)
    assert portal.requests == []


def test_behind_a_path_it_does_not_matter_whether_the_proxy_removes_it(tmp_path: Path) -> None:
    async def scenario(client: httpx2.AsyncClient) -> None:
        for path, status in (
            ("/apps/notices/mcp", 200),
            ("/mcp", 200),
            ("/apps/noticesx/mcp", 404),
            ("/apps/notices/apps/notices/mcp", 404),
            ("/apps/notices", 404),
            ("/other/mcp", 404),
        ):
            assert (path, (await call(client, path=path)).status_code) == (path, status)
            assert (await call(client, path=path, headers={})).status_code == 401
        for path in ("/healthz", "/apps/notices/healthz"):
            assert (await client.get(path)).json() == {"status": "ok"}

    serve(tmp_path, FakePortal(), scenario, public_path="/apps/notices")


def test_a_wrong_address_is_not_redirected(tmp_path: Path) -> None:
    """A redirect would lead to an address without HTTPS, as the proxy hides the real one."""

    async def scenario(client: httpx2.AsyncClient) -> None:
        assert (await call(client, path="/mcp/")).status_code == 404

    serve(tmp_path, FakePortal(), scenario)


def test_the_settings_reach_the_tools(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", attachments={"x": b"12345"})])

    async def scenario(client: httpx2.AsyncClient) -> None:
        async def tool(name: str, **arguments: Any) -> list[Any]:
            result = (await call(client, name, arguments)).json()["result"]
            return [json.loads(block["text"]) for block in result["content"]]

        listed = await tool("list_notices")
        [notice] = (await tool("get_notices", ids=[listed[1]["external_data"][0]["id"]]))[1][
            "external_data"
        ]
        [file] = notice["attachments"]
        assert not file["archived"]
        [answer] = await tool("get_attachment", id=file["id"])
        assert answer["server"]["failures"][0]["code"] == "attachment_too_large_to_relay"

    serve(tmp_path, portal, scenario, max_archive_file_bytes=4, max_binary_bytes=4)


# --- Start and stop ------------------------------------------------------------------------


def test_the_start_restores_what_a_crash_left_as_read(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a")])

    async def lists(client: httpx2.AsyncClient) -> None:
        assert (await call(client)).status_code == 200

    async def waits(client: httpx2.AsyncClient) -> None:
        while not portal.notices[0].unread:  # noqa: ASYNC110 - the portal has no event
            await asyncio.sleep(0)

    serve(tmp_path, portal, lists)
    clock = FakeClock()
    with open_archive(settings(tmp_path), clock) as archive:
        [record] = archive.records()
        archive.journal_add(record.id, record.list_key, 0, 1)
    portal.notices[0].unread = False
    serve(tmp_path, portal, waits)
    assert portal.notices[0].unread


class RealWait(FakeClock):
    """The portal takes longer than the app would need to stop."""

    async def sleep(self, seconds: float) -> None:
        self.elapsed += seconds
        await asyncio.sleep(0.02)


def test_a_stop_ends_a_running_download(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", attachments={"x": b"1"})])
    answer = portal.transport()
    receiving = asyncio.Event()

    class Endless(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            if b"%3Aj_idt532=" in request.content:
                receiving.set()
                await asyncio.Event().wait()
            return await answer.handle_async_request(request)

    async def main() -> None:
        clock = FakeClock()
        with open_archive(settings(tmp_path), clock) as archive:
            app = create_app(settings(tmp_path), archive, clock=clock, transport=Endless())
            client = httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app), base_url="http://127.0.0.1:8000"
            )
            async with asyncio.timeout(10), running(app), client:
                answer = (await call(client)).json()["result"]["content"][1]["text"]
                [notice] = json.loads(answer)["external_data"]
                fetching = asyncio.create_task(call(client, "get_notices", {"ids": [notice["id"]]}))
                await receiving.wait()
                app.stop()
                assert "not_completed" in (await fetching).text

    asyncio.run(main())
    assert portal.notices[0].unread


def test_the_stop_waits_until_opened_notices_are_unread_again(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a"), FakeNotice("b"), FakeNotice("c")])
    calls: list[asyncio.Task[httpx2.Response]] = []

    async def scenario(client: httpx2.AsyncClient) -> None:
        answer = (await call(client)).json()["result"]["content"][1]["text"]
        ids = [entry["id"] for entry in json.loads(answer)["external_data"]]
        opening = asyncio.Event()
        before_request(portal, "funcForm%3Aopen", opening.set)
        calls.append(asyncio.create_task(call(client, "get_notices", {"ids": ids})))
        await opening.wait()
        calls[0].cancel()  # uvicorn gives up the open requests

    serve(tmp_path, portal, scenario, RealWait())
    assert [notice.unread for notice in portal.notices] == [True, True, True]
    assert opened(portal)


# --- Log -----------------------------------------------------------------------------------


@pytest.fixture
def log() -> Generator[io.StringIO]:
    root = logging.getLogger()
    before = root.handlers[:], root.level
    levels = {name: logging.getLogger(name).level for name in ("notices_mcp", "mcp", "uvicorn")}
    stream = io.StringIO()
    configure_logging(stream)
    yield stream
    root.handlers[:], root.level = before
    logging.captureWarnings(False)
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)


def test_a_call_leaves_one_line_without_content(tmp_path: Path, log: io.StringIO) -> None:
    async def scenario(client: httpx2.AsyncClient) -> None:
        await call(client)
        await call(client, headers={})

    serve(tmp_path, FakePortal([FakeNotice("marker-title")]), scenario)
    lines = log.getvalue().splitlines()
    assert sum("tool=list_notices" in line for line in lines) == 1
    assert sum("refused" in line for line in lines) == 1
    assert "marker" not in log.getvalue()
    assert "portal.example" not in log.getvalue()


def test_libraries_cannot_write_messages_of_exceptions(log: io.StringIO) -> None:
    for name in ("uvicorn.error", "mcp.server.runner", "asyncio", "httpx2"):
        logger = logging.getLogger(name)
        try:
            raise ValueError("marker-1")
        except ValueError as error:
            logger.exception("handler for %r failed", "marker-2")
            logger.error(error)  # uvicorn does this
            logger.error("Task failed: exception=%s\n%s" % ("", error))  # noqa: UP031
        logger.info("HTTP Request: %s", "marker-3")
    assert "marker" not in log.getvalue()
    assert "ValueError" in log.getvalue()
    assert "handler for %r failed" in log.getvalue()
    assert "HTTP Request" not in log.getvalue()


def test_a_warning_shows_only_its_kind_and_place(log: io.StringIO) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("always")
        logging.captureWarnings(True)
        warnings.warn("marker: text", UserWarning, stacklevel=1)
    assert "test_app.py" in log.getvalue()
    assert "UserWarning" in log.getvalue()
    assert "marker" not in log.getvalue()


def test_a_library_that_formats_early_shows_only_the_first_line() -> None:
    record = logging.LogRecord("uvicorn", 40, "server.py", 7, "one\nmarker", None, None)
    assert LogFormatter().format(record).endswith("one")
