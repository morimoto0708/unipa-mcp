"""Finishing within the response time, and going on with the next call."""

import asyncio
from pathlib import Path

import pytest
from fake_portal import FakeNotice, FakePortal
from support import Desk, before_request, failures, listed, opened, slow_down, texts

from notices_mcp.models import AttachmentStatus, ErrorCode
from notices_mcp.service import NoticeQuery, NoticeResult, PortalStatus

NOT_COMPLETED = ErrorCode.NOT_COMPLETED


def received(portal: FakePortal, position: int) -> int:
    """How often the file at this position was asked for."""
    button = f"pkx02201:ch:appendList:{position}:j_idt532"
    return sum(button in request.fields for request in portal.requests)


def file_request(content: bytes) -> int | None:
    """The position of the file that a request receives."""
    before, found, _ = content.partition(b"%3Aj_idt532=")
    return int(before.rpartition(b"%3A")[2]) if found else None


async def timed(desk: Desk, *ids: str, force: bool = False) -> NoticeResult:
    started = desk.clock.elapsed
    result = await desk.service.get_notices(NoticeQuery(ids, force=force))
    assert desk.clock.elapsed - started <= 60
    assert all(notice.unread for notice in desk.portal.notices)
    assert desk.archive.journal() == []
    return result


def test_what_fits_is_returned_and_the_rest_follows_later(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice(f"n{n}", f"b{n}") for n in range(10)])

    async def scenario(desk: Desk) -> None:
        ids = await listed(desk)
        slow_down(desk, lambda _: 2)
        first = await timed(desk, *ids)
        assert first.portal.status is PortalStatus.CURRENT
        done = len(first.notices)
        assert 2 < done < 10
        assert texts(first) == [f"b{n}" for n in range(done)]
        assert failures(first) == [(each, NOT_COMPLETED) for each in ids[done:]]
        assert all(failure.retry for failure in first.failures)

        result = first
        for _ in range(9):
            if not result.failures:
                break
            result = await timed(desk, *ids)
        assert texts(result) == [f"b{n}" for n in range(10)]
        assert len(opened(portal)) == 10  # none twice

    Desk(tmp_path, portal).run(scenario)


@pytest.mark.parametrize("title", ["a", "twin"])
@pytest.mark.parametrize("force", [False, True])
def test_a_repeated_call_downloads_only_what_is_missing(
    tmp_path: Path, title: str, force: bool
) -> None:
    files = {f"f{n}": bytes([n]) for n in range(4)}
    portal = FakePortal([FakeNotice(title, "text", attachments=files), FakeNotice("twin")])

    async def scenario(desk: Desk) -> None:
        first = (await listed(desk))[0]
        slow_down(desk, lambda content: 9 if file_request(content) is not None else 0.2)
        result = await timed(desk, first, force=force)
        assert (result.notices, failures(result)) == ((), [(first, NOT_COMPLETED)])
        assert "repeat" in result.failures[0].message
        result = await timed(desk, first, force=force)
        assert (texts(result), result.failures) == (["text"], ())
        attachments = result.notices[0].content.attachments
        assert [file.file_name for file in attachments] == list(files)
        for file, data in zip(attachments, files.values(), strict=True):
            handle = desk.archive.open_content(file.id)
            assert handle
            assert handle.read(0, 9) == data
        assert sum(received(portal, n) for n in range(4)) <= 5  # one was cut off
        assert received(portal, 0) == received(portal, 1) == 1

    Desk(tmp_path, portal).run(scenario)


@pytest.mark.parametrize("change", ["text", "time"])
def test_an_earlier_attempt_counts_only_if_it_is_recent_and_the_same(
    tmp_path: Path, change: str
) -> None:
    notice = FakeNotice("a", "text", attachments={f"f{n}": b"1" for n in range(4)})
    portal = FakePortal([notice])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        slow_down(desk, lambda content: 9 if file_request(content) is not None else 0.2)
        assert failures(await timed(desk, a)) == [(a, NOT_COMPLETED)]
        if change == "text":
            notice.body = "another text"
        else:
            desk.clock.elapsed += 15 * 60
        await timed(desk, a)
        assert received(portal, 0) == 2

    Desk(tmp_path, portal).run(scenario)


def test_a_file_that_alone_needs_more_than_a_call_is_given_up(tmp_path: Path) -> None:
    files = {"small": b"1", "endless": b"2", "last": b"3"}
    portal = FakePortal([FakeNotice("a", "one"), FakeNotice("b", "two", attachments=files)])

    async def scenario(desk: Desk) -> None:
        a, b = await listed(desk)
        slow_down(desk, lambda content: 500 if file_request(content) == 1 else 0.2)
        result = await timed(desk, a, b)
        assert (texts(result), failures(result)) == (["one"], [(b, NOT_COMPLETED)])
        # This time the file has the whole call for itself, also if others are asked for again.
        result = await timed(desk, a, b, force=True)
        assert failures(result) == [(b, NOT_COMPLETED), (a, NOT_COMPLETED)]
        result = await timed(desk, b)
        assert (texts(result), result.failures) == (["two"], ())
        assert [file.status for file in result.notices[0].content.attachments] == [
            AttachmentStatus.ARCHIVED,
            AttachmentStatus.FAILED,
            AttachmentStatus.ARCHIVED,
        ]
        assert received(portal, 1) == 2

    Desk(tmp_path, portal).run(scenario)


def test_requests_are_kept_for_the_restoration(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice(f"n{n}") for n in range(10)])

    async def scenario(desk: Desk) -> None:
        ids = await listed(desk)
        started = desk.clock.now()
        result = await timed(desk, *ids)
        assert 1 <= len(result.notices) < 10
        done = len(result.notices)
        assert failures(result) == [(each, ErrorCode.HOURLY_LIMIT) for each in ids[done:]]
        assert result.portal.available_at
        assert result.portal.available_at > started
        assert len(portal.requests) <= 25

    Desk(tmp_path, portal, per_hour=25).run(scenario)


def test_notices_that_are_read_need_no_reserve(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice(f"n{n}", unread=False) for n in range(10)])

    async def scenario(desk: Desk) -> None:
        ids = await listed(desk)
        slow_down(desk, lambda _: 3)
        started = desk.clock.elapsed
        result = await desk.service.get_notices(NoticeQuery(tuple(ids)))
        assert 40 < desk.clock.elapsed - started <= 60
        assert len(result.notices) >= 8

    Desk(tmp_path, portal).run(scenario)


def test_a_call_that_does_not_get_its_turn_in_time_says_so(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a")])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        slow_down(desk, lambda _: 500)
        result = await timed(desk, a)
        assert failures(result) == [(a, NOT_COMPLETED)]
        assert result.portal.reason is NOT_COMPLETED
        assert opened(portal) == []

    Desk(tmp_path, portal).run(scenario)


def test_when_the_server_stops_no_further_notice_is_opened(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a"), FakeNotice("b"), FakeNotice("c")])

    async def scenario(desk: Desk) -> None:
        ids = await listed(desk)
        finishing: list[asyncio.Task[None]] = []
        before_request(
            portal,
            "funcForm%3Aopen",
            lambda: finishing.append(asyncio.create_task(desk.service.finish())),
        )
        result = await desk.service.get_notices(NoticeQuery(tuple(ids)))
        await finishing[0]
        done = len(opened(portal))
        assert 1 <= done < 3
        assert [notice.id for notice in result.notices] == ids[:done]
        assert failures(result) == [(each, NOT_COMPLETED) for each in ids[done:]]
        assert [notice.unread for notice in portal.notices] == [True, True, True]

    Desk(tmp_path, portal).run(scenario)
