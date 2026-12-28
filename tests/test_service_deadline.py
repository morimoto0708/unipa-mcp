"""Finishing within the response time, and going on with the next call."""

import asyncio
from pathlib import Path

import httpx2
import pytest
from annotated_types import Ge
from fake_portal import FakeNotice, FakePortal
from support import Desk, before_request, failures, listed, opened, slow_down, texts

from notices_mcp.config import Settings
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
        assert len(portal.requests) <= 30

    Desk(tmp_path, portal, per_hour=30).run(scenario)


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


@pytest.mark.parametrize(
    ("limit", "fault", "reminders", "files"),
    [  # those at which too small a reserve shows
        (30, "none", 0, 2),
        (30, "toggle", 1, 0),
        (33, "toggle", 0, 5),
        (35, "opening", 1, 2),
        (33, "connection", 0, 2),
        (33, "page", 0, 2),
    ],
)
def test_the_hourly_limit_never_leaves_a_notice_read(
    tmp_path: Path, limit: int, fault: str, reminders: int, files: int
) -> None:
    """With more notices than the first page shows, a list costs four requests."""
    content = {f"f{n}": b"1" for n in range(files)}
    portal = FakePortal(
        [FakeNotice(f"n{n}", attachments=content if n < 3 else {}) for n in range(17)]
    )
    portal.survey_reminders = reminders

    def lose_page() -> None:
        for session in portal._sessions.values():  # pyright: ignore[reportPrivateUsage]
            session.prepared = ""

    def lose_connection() -> None:
        portal.fail_next_with = httpx2.ConnectError("")

    async def scenario(desk: Desk) -> None:
        ids = (await listed(desk))[:3]
        match fault:
            case "opening":
                before_request(portal, "source=funcForm%3Aopen%3A1", portal.expire_session)
            case "toggle":
                before_request(portal, "source=funcForm%3Aunread", portal.expire_session)
            case "connection":
                before_request(portal, "%3Aj_idt532=", lose_connection)
            case "page":
                before_request(portal, "%3Aj_idt532=", lose_page)
            case _:
                pass
        result = await desk.service.get_notices(NoticeQuery(tuple(ids)))
        assert all(notice.unread for notice in portal.notices)
        assert ErrorCode.UNREAD_NOT_RESTORED not in {code for _, code in failures(result)}
        assert desk.archive.journal() == []
        assert len(portal.requests) <= limit

    Desk(tmp_path, portal, per_hour=limit).run(scenario)


def test_the_smallest_hourly_limit_still_allows_to_fetch_a_notice(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice(f"n{n}", f"b{n}", attachments={"f": b"1"}) for n in range(17)])

    async def scenario(desk: Desk) -> None:
        first = (await listed(desk))[0]
        desk.clock.elapsed += 3600
        await desk.service.get_notices(NoticeQuery((first,)))
        desk.clock.elapsed += 3600
        assert texts(await desk.service.get_notices(NoticeQuery((first,)))) == ["b0"]

    minimum = next(
        each.ge
        for each in Settings.model_fields["requests_per_hour"].metadata
        if isinstance(each, Ge)
    )
    assert isinstance(minimum, int)
    Desk(tmp_path, portal, per_hour=minimum).run(scenario)


def test_the_smallest_response_time_allows_to_fetch_a_notice(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", "text")])

    async def scenario(desk: Desk) -> None:
        desk.service._response_seconds = 30  # pyright: ignore[reportPrivateUsage]
        [a] = await listed(desk)
        assert texts(await timed(desk, a)) == ["text"]  # right after the list

    Desk(tmp_path, portal).run(scenario)


def test_a_portal_that_is_too_slow_points_to_the_setting(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a")])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        slow_down(desk, lambda _: 5)
        [failure] = (await timed(desk, a)).failures
        assert failure.code is NOT_COMPLETED
        assert "RESPONSE_TIME_SECONDS" in failure.message

    Desk(tmp_path, portal).run(scenario)
