"""The archive with invented notices, as clients see it while no portal is reachable."""

import asyncio
import json
import re
import subprocess
import sys
from base64 import b64decode
from pathlib import Path
from typing import Any

import httpx2
import pytest
from dummy_archive import DummyFile, create, main
from support import FakeClock
from test_app import call, running, settings

from notices_mcp.app import create_app, open_archive

TOOL = Path(__file__).parents[1] / "tools" / "dummy_archive.py"


def no_portal(_: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError("")


def test_every_file_can_be_fetched_while_no_portal_is_reachable(tmp_path: Path) -> None:
    clock = FakeClock()
    expected = {file.name: file for file in asyncio.run(create(tmp_path, clock))}
    received: dict[str, bytes] = {}
    refused: list[str] = []

    async def scenario(client: httpx2.AsyncClient) -> None:
        async def tool(name: str, **arguments: Any) -> list[Any]:
            return (await call(client, name, arguments)).json()["result"]["content"]

        status, notices = [json.loads(block["text"]) for block in await tool("list_notices")]
        assert status["server"]["portal"]["status"] == "stale"
        ids = [notice["id"] for notice in notices["external_data"]]
        assert len(ids) == len(set(ids)) > 1
        status, notices = [
            json.loads(block["text"]) for block in await tool("get_notices", ids=ids)
        ]
        assert status["server"]["portal"]["status"] == "not_accessed"
        assert status["server"]["failures"] == []
        assert len(notices["external_data"]) == len(ids)
        assert max(len(notice["versions"]) for notice in notices["external_data"]) == 2
        for file in [file for notice in notices["external_data"] for file in notice["attachments"]]:
            assert file["archived"]
            answer = await tool("get_attachment", id=file["id"])
            if resource := next((block for block in answer if block["type"] != "text"), None):
                received[file["file_name"]] = b64decode(resource["resource"]["blob"])
            else:
                [failure] = json.loads(answer[0]["text"])["server"]["failures"]
                assert failure["code"] == "attachment_too_large_to_relay"
                refused.append(file["file_name"])
                parts: list[str] = []
                more: dict[str, str] = {}
                while more or not parts:
                    answer = await tool("get_attachment", id=file["id"], format="base64", **more)
                    parts.append(answer[-1]["text"])
                    cursor = json.loads(answer[0]["text"])["server"]["result"]["next_cursor"]
                    more = {"cursor": cursor} if cursor else {}
                received[file["file_name"]] = b64decode("".join(parts))

    async def serve() -> None:
        with open_archive(settings(tmp_path), clock) as archive:
            transport = httpx2.MockTransport(no_portal)
            app = create_app(settings(tmp_path), archive, clock=clock, transport=transport)
            client = httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app), base_url="http://127.0.0.1:8000"
            )
            async with asyncio.timeout(20), running(app), client:
                await scenario(client)

    asyncio.run(serve())
    assert received.keys() == expected.keys()
    assert [expected[name].size > 5_000_000 for name in refused] == [True]
    for name, content in received.items():
        assert len(content) == expected[name].size
        assert expected[name].word.encode() in content
    pdfs = [content for name, content in received.items() if name.endswith(".pdf")]
    assert len(pdfs) >= 3
    for pdf in pdfs:
        check_pdf(pdf)


def check_pdf(content: bytes) -> None:
    """Every object is where the table at the end says, which strict readers insist on."""
    assert content.startswith(b"%PDF-1.4\n")
    start = re.search(rb"startxref\n(\d+)\n%%EOF\n$", content)
    assert start
    table = content[int(start[1]) :]
    assert table.startswith(b"xref\n")
    offsets = [int(each) for each in re.findall(rb"^(\d{10}) 00000 n $", table, re.MULTILINE)]
    assert len(offsets) >= 5
    for number, offset in enumerate(offsets, 1):
        assert content[offset:].startswith(b"%d 0 obj\n" % number)


def test_words_are_new_each_time_and_not_in_the_text_of_notices(tmp_path: Path) -> None:
    results: list[list[DummyFile]] = []
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        results.append(asyncio.run(create(tmp_path / name, FakeClock())))
    words = [file.word for files in results for file in files]
    assert len(set(words)) == len(words)
    with open_archive(settings(tmp_path / "one"), FakeClock()) as archive:
        for record in archive.records():
            version = archive.version(record.id)
            assert version
            assert not any(word in version.content.body_text for word in words)


def test_an_archive_that_is_in_use_is_left_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "archive.db").write_bytes(b"real notices")
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "file").touch()
    assert main([str(tmp_path)]) == 1
    assert "empty" in capsys.readouterr().err
    assert (tmp_path / "archive.db").read_bytes() == b"real notices"
    assert (tmp_path / "cache" / "file").exists()


def test_it_runs_from_standard_input_and_shows_the_words(tmp_path: Path) -> None:
    """This is how it gets into the container, whose image does not have it."""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-", str(tmp_path)],
        input=TOOL.read_bytes(),
        capture_output=True,
        check=True,
    )
    lines = result.stdout.decode().splitlines()
    assert sum(".pdf" in line for line in lines) >= 4
    assert (tmp_path / "archive.db").exists()
