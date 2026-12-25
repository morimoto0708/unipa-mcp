"""The finished server through its HTTP interface: the main flows, and what must never leak."""

import inspect
import io
import json
import sqlite3
from base64 import b64decode
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fake_portal import PASSWORD, USER_ID, FakeNotice, FakePortal
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types import BlobResourceContents, EmbeddedResource, TextContent
from test_app import AUTHORIZED, TOKEN, call, serve

from notices_mcp.archive import Archive
from notices_mcp.board import NoticeBoard
from notices_mcp.pacer import Pacer
from notices_mcp.service import NoticeService
from notices_mcp.session import PortalSession

FILE = bytes(range(256)) * 80  # more than one part as base64

# --- Main flows ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "version"), [("legacy", "2025-11-25"), ("2026-07-28", "2026-07-28")]
)
def test_a_client_of_each_version_gets_everything(tmp_path: Path, mode: str, version: str) -> None:
    portal = FakePortal(
        [
            FakeNotice("first", body="old text", attachments={"a.pdf": FILE}),
            FakeNotice("second", unread=False),
        ]
    )

    async def scenario(http: httpx2.AsyncClient) -> None:
        http.headers.update(AUTHORIZED)
        transport = streamable_http_client("http://127.0.0.1:8000/mcp", http_client=http)
        async with Client(transport, mode=mode) as client:
            assert client.protocol_version == version

            async def tool(name: str, **arguments: Any) -> tuple[dict[str, Any], Any, list[Any]]:
                result = await client.call_tool(name, arguments)
                assert not result.is_error
                texts = [
                    json.loads(block.text)
                    for block in result.content[:2]
                    if isinstance(block, TextContent)
                ]
                return texts[0]["server"], texts[1]["external_data"], list(result.content[2:])

            tools = (await client.list_tools()).tools
            assert {each.name for each in tools} == {
                "list_notices",
                "get_notices",
                "get_attachment",
            }

            status, listed, _ = await tool("list_notices")
            assert status["portal"]["status"] == "current"
            assert {each["title"]: each["unread"] for each in listed} == {
                "first": True,
                "second": False,
            }
            [first] = [each["id"] for each in listed if each["title"] == "first"]

            _, [notice], _ = await tool("get_notices", ids=[first])
            assert (notice["source"], notice["body"]) == ("portal", "old text")
            [file] = notice["attachments"]

            portal.notices[0].body = "new text"
            before = len(portal.requests)
            _, [notice], _ = await tool("get_notices", ids=[first])
            assert (notice["source"], notice["body"]) == ("archive", "old text")
            _, _, [block] = await tool("get_attachment", id=file["id"])
            assert isinstance(block, EmbeddedResource)
            assert isinstance(block.resource, BlobResourceContents)
            assert b64decode(block.resource.blob) == FILE
            parts: list[str] = []
            cursor: dict[str, str] = {}
            while not parts or cursor:
                status, _, [block] = await tool(
                    "get_attachment", id=file["id"], format="base64", **cursor
                )
                parts.append(block.text)
                following = status["result"]["next_cursor"]
                cursor = {"cursor": following} if following else {}
            assert len(parts) > 1
            assert b64decode("".join(parts)) == FILE
            assert len(portal.requests) == before  # all of this came from the archive

            _, [notice], _ = await tool("get_notices", ids=[first], force=True)
            assert (notice["change"], notice["body"]) == ("updated", "new text")
            assert (notice["version"], len(notice["versions"])) == (2, 2)
            _, [notice], _ = await tool("get_notices", ids=[first], version=1)
            assert notice["body"] == "old text"

    serve(tmp_path, portal, scenario, max_text_chars=10_000)
    assert [notice.unread for notice in portal.notices] == [True, False]


# --- Leaks ---------------------------------------------------------------------------------

FAILURE = "marker-failure"
NEVER_IN_ANSWERS = (USER_ID, PASSWORD, TOKEN, "marker-session", FAILURE)
FAILURES: dict[str, Callable[[], Exception]] = {
    "network": lambda: httpx2.ReadError(f"{FAILURE} {PASSWORD}"),
    "defect": lambda: ValueError(f"{FAILURE} {PASSWORD}\n{USER_ID}"),
    "disk": lambda: OSError(28, FAILURE, "/data/marker-path"),
    "database": lambda: sqlite3.OperationalError(FAILURE),
}


def marked_portal() -> FakePortal:
    """Everything private in it contains the word `marker`."""
    return FakePortal(
        [
            FakeNotice("marker-title", attachments={"marker-file.pdf": b"marker-data"}),
            FakeNotice("marker-title-2", unread=False),
        ]
    )


def use_everything(
    directory: Path,
    portal: FakePortal,
    *,
    start: Callable[[], None] = lambda: None,
    end: Callable[[], None] = lambda: None,
) -> tuple[str, set[str]]:
    """Call every tool, as far as the answers allow, and return the answers and their codes."""
    answers: list[str] = []
    codes: set[str] = set()

    async def scenario(client: httpx2.AsyncClient) -> None:
        async def tool(name: str, **arguments: Any) -> list[dict[str, Any]]:
            response = await call(client, name, arguments)
            answers.append(f"{response.headers} {response.text}")
            blocks = response.json()["result"]["content"]
            server = json.loads(blocks[0]["text"])["server"]
            codes.update(failure["code"] for failure in server["failures"])
            codes.update(alert["code"] for alert in server["alerts"])
            if server["portal"] and server["portal"]["reason"]:
                codes.add(server["portal"]["reason"])
            if name == "get_attachment" or len(blocks) == 1:
                return []
            return json.loads(blocks[1]["text"])["external_data"]

        start()
        ids = [each["id"] for each in await tool("list_notices", title_contains="marker")]
        notices = await tool("get_notices", ids=ids or ["marker-id"])
        for file in [file for notice in notices for file in notice["attachments"]]:
            for form in ("binary", "base64"):
                await tool("get_attachment", id=file["id"], format=form)
        portal.expire_session()
        await tool("get_notices", ids=ids or ["marker-id"], force=True)
        await tool("get_attachment", id="marker-id")
        await tool("marker-tool", marker="marker")
        end()

    serve(directory, portal, scenario)
    return "\n".join(answers), codes


def assert_no_leak(answers: str, log: io.StringIO) -> None:
    assert [each for each in NEVER_IN_ANSWERS if each in answers] == []
    assert "tool=list_notices" in log.getvalue()  # the log was really recorded
    assert "marker" not in log.getvalue()
    assert "portal.example" not in log.getvalue()


def count_requests(directory: Path) -> int:
    portal = marked_portal()
    use_everything(directory, portal)
    return len(portal.requests)


def test_without_a_failure_only_the_content_is_in_the_answers(
    tmp_path: Path, log: io.StringIO
) -> None:
    answers, codes = use_everything(tmp_path, marked_portal())
    for content in ("marker-title", "marker-body", "marker-sender", "marker-file.pdf"):
        assert content in answers
    assert codes == {"unknown_id", "invalid_arguments"}
    assert_no_leak(answers, log)


@pytest.mark.parametrize("failure", ["network", "defect", "redirect", "maintenance", "expired"])
def test_no_failure_of_any_portal_request_leaks(
    tmp_path: Path, log: io.StringIO, failure: str
) -> None:
    """One run for each request, in which exactly this one fails."""
    (tmp_path / "count").mkdir()
    seen: set[str] = set()
    for number in range(count_requests(tmp_path / "count")):
        portal = marked_portal()

        def fail(_: httpx2.Request, portal: FakePortal = portal, number: int = number) -> None:
            now = len(portal.requests) == number + 1
            portal.maintenance = now and failure == "maintenance"
            if now and failure == "redirect":
                portal.redirect_next_to = f"https://{FAILURE}.example/?{PASSWORD}"
            elif now and failure == "expired":
                portal.expire_session()
            elif now and failure in FAILURES:
                portal.fail_next_with = FAILURES[failure]()

        portal.before_answer = fail
        (tmp_path / str(number)).mkdir()
        answers, codes = use_everything(tmp_path / str(number), portal)
        assert len(portal.requests) > number
        assert_no_leak(answers, log)
        seen |= codes
    expected = {"defect": "internal_error", "expired": "unknown_id"}
    assert expected.get(failure, "portal_unavailable") in seen


def methods() -> list[tuple[type, str, str]]:
    """Every public method of each layer, with the failures that it can have."""
    return [
        (layer, name, failure)
        for layer in (Archive, Pacer, PortalSession, NoticeBoard, NoticeService)
        for name, member in vars(layer).items()
        if inspect.isfunction(member) and not name.startswith("_")
        for failure in (("defect", "disk", "database") if layer is Archive else ("defect",))
    ]


@pytest.mark.parametrize(("layer", "name", "failure"), methods())
def test_no_failure_inside_the_server_leaks(
    tmp_path: Path,
    log: io.StringIO,
    monkeypatch: pytest.MonkeyPatch,
    layer: type,
    name: str,
    failure: str,
) -> None:
    original = getattr(layer, name)
    failing = False

    def method(*arguments: Any, **named: Any) -> Any:
        if failing:
            raise FAILURES[failure]()
        return original(*arguments, **named)

    def switch() -> None:
        nonlocal failing
        failing = not failing

    monkeypatch.setattr(layer, name, method)
    answers, _ = use_everything(tmp_path, marked_portal(), start=switch, end=switch)
    assert_no_leak(answers, log)


@pytest.mark.parametrize("problem", ["rejected", "never", "unknown page"])
def test_no_failure_of_the_login_leaks(tmp_path: Path, log: io.StringIO, problem: str) -> None:
    portal = marked_portal()
    if problem == "rejected":
        portal.password = "marker-other"
    portal.sessions_never_work = problem == "never"
    portal.unknown_page_after_login = problem == "unknown page"
    answers, codes = use_everything(tmp_path, portal)
    assert codes & {"login_stopped", "portal_session_failed", "portal_unavailable"}
    assert_no_leak(answers, log)


def test_a_login_stop_that_cannot_be_stored_leaks_nothing(
    tmp_path: Path, log: io.StringIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object) -> None:
        raise FAILURES["database"]()

    portal = marked_portal()
    portal.password = "marker-other"
    monkeypatch.setattr(Archive, "set", fail)
    answers, codes = use_everything(tmp_path, portal)
    assert "login_stopped" in codes
    assert "login stop not stored" in log.getvalue()
    assert_no_leak(answers, log)


def test_a_malformed_request_leaves_nothing_in_the_log(tmp_path: Path, log: io.StringIO) -> None:
    answers: list[str] = []

    async def scenario(client: httpx2.AsyncClient) -> None:
        await call(client)
        json_type = {"Content-Type": "application/json", "Accept": "application/json"}
        for headers, body in (
            (AUTHORIZED | json_type, b'{"marker'),
            (AUTHORIZED | json_type, b'{"jsonrpc": "2.0", "id": "marker", "method": "marker"}'),
            (AUTHORIZED | json_type, b'{"jsonrpc": "2.0", "id": 1, "method": ["marker"]}'),
            (AUTHORIZED | json_type | {"MCP-Protocol-Version": "marker"}, b"{}"),
            (AUTHORIZED | json_type | {"Host": "marker.example"}, b"{}"),
            (AUTHORIZED | json_type | {"Origin": "https://marker.example"}, b"{}"),
            (AUTHORIZED | {"Content-Type": "text/marker"}, b"marker"),
            ({"Authorization": "Bearer marker-wrong"}, b"marker"),
        ):
            for path in ("/mcp", "/marker?marker=marker"):
                response = await client.post(path, content=body, headers=headers)
                assert response.status_code >= 400 or "error" in response.json()
                answers.append(f"{response.headers} {response.text}")

    serve(tmp_path, marked_portal(), scenario)
    assert_no_leak("\n".join(answers), log)
