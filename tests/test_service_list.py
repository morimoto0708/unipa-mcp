import asyncio
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path

import httpx2
import pytest
from fake_portal import FakeNotice, FakePortal
from support import Desk, FakeClock

from notices_mcp.archive import VersionDraft
from notices_mcp.models import (
    CursorExpired,
    ErrorCode,
    InvalidArguments,
    Period,
    PostingStatus,
    VersionContent,
)
from notices_mcp.service import ListedNotice, ListQuery, ListResult, NoticeQuery, PortalStatus


def titles(result: ListResult) -> list[str]:
    return [notice.title for notice in result.notices]


def by_title(result: ListResult) -> dict[str, ListedNotice]:
    return {notice.title: notice for notice in result.notices}


def keep_body(desk: Desk, *kept: str) -> None:
    """Archive a body for notices that are in the catalog already."""
    for record in desk.archive.records():
        if record.title in kept:
            content = VersionContent(record.title, "body", "", "", Period(None, None), ())
            draft = VersionDraft(content, "body", True, desk.clock.now())
            desk.archive.save_version(record.id, draft)


def test_the_list_shows_what_the_portal_shows(tmp_path: Path) -> None:
    portal = FakePortal(
        [
            FakeNotice("a", attention=True),
            FakeNotice("b", unread=False, posted_on="2020/01/02"),
        ]
    )

    async def scenario(desk: Desk) -> None:
        result = await desk.service.list_notices(ListQuery())
        assert result.portal.status is PortalStatus.CURRENT
        assert result.portal.list_checked_at == desk.clock.now()
        assert (result.portal.reason, result.portal.available_at) == (None, None)
        assert (result.total, result.next_cursor) == (2, None)
        a, b = result.notices
        assert (a.title, a.unread, a.attention, a.posted_on) == ("a", True, True, date(2026, 4, 1))
        assert (b.title, b.unread, b.attention, b.posted_on) == (
            "b",
            False,
            False,
            date(2020, 1, 2),
        )
        assert (a.posting_status, a.archived, a.content_fetched_at) == ("posted", False, None)
        first_seen = desk.clock.now()
        keep_body(desk, "a")
        kept_at = desk.clock.now()
        again = (await desk.service.list_notices(ListQuery())).notices[0]
        assert (again.id, again.first_seen_at) == (a.id, first_seen)
        assert (again.archived, again.content_fetched_at) == (True, kept_at)

    Desk(tmp_path, portal).run(scenario)
    assert [notice.unread for notice in portal.notices] == [True, False]


def test_archived_notices_that_were_removed_are_merged_into_the_list(tmp_path: Path) -> None:
    portal = FakePortal(
        [
            FakeNotice("old", posted_on="2026/03/01"),
            FakeNotice("older", posted_on="2026/02/01"),
            FakeNotice("never read"),
        ]
    )

    async def scenario(desk: Desk) -> None:
        await desk.service.list_notices(ListQuery())
        keep_body(desk, "older", "old")
        portal.notices = [FakeNotice("new")]
        result = await desk.service.list_notices(ListQuery())
        assert [(n.title, n.posting_status) for n in result.notices] == [
            ("new", PostingStatus.POSTED),
            ("old", PostingStatus.REMOVED),
            ("older", PostingStatus.REMOVED),
        ]

    Desk(tmp_path, portal).run(scenario)


def test_an_incomplete_list_is_not_called_current_and_removes_nothing(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice(f"n{n}") for n in range(17)])

    async def scenario(desk: Desk) -> None:
        first = await desk.service.list_notices(ListQuery())
        portal.show_all_works = False
        result = await desk.service.list_notices(ListQuery())
        assert result.portal.status is PortalStatus.STALE
        assert result.portal.reason is ErrorCode.PORTAL_UNAVAILABLE
        assert result.portal.list_checked_at == first.portal.list_checked_at
        assert sorted(titles(result)) == sorted(titles(first))
        assert {notice.posting_status for notice in result.notices} == {PostingStatus.POSTED}

    Desk(tmp_path, portal).run(scenario)


def test_like_notices_get_identifiers_of_their_own_that_stay_the_same(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("twin"), FakeNotice("x"), FakeNotice("twin", unread=False)])

    async def scenario(desk: Desk) -> None:
        result = await desk.service.list_notices(ListQuery())
        first, _, second = result.notices
        assert first.id.startswith("p-")
        assert second.id.startswith("p-")
        assert first.id != second.id
        assert (first.unread, second.unread) == (True, False)
        assert (first.posting_status, first.archived) == (PostingStatus.POSTED, False)
        again = await desk.service.list_notices(ListQuery())
        assert [notice.id for notice in again.notices] == [
            first.id,
            result.notices[1].id,
            second.id,
        ]
        assert again.notices[0].first_seen_at == first.first_seen_at

    Desk(tmp_path, portal).run(scenario)


def test_an_archived_notice_that_may_be_another_one_stays_in_the_list(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a"), FakeNotice("b")])

    async def scenario(desk: Desk) -> None:
        await desk.service.list_notices(ListQuery())
        keep_body(desk, "a")
        portal.notices += [FakeNotice("a"), FakeNotice("b")]
        result = await desk.service.list_notices(ListQuery())
        shown = sorted((n.title, n.posting_status, n.archived) for n in result.notices)
        posted, unconfirmed = PostingStatus.POSTED, PostingStatus.UNCONFIRMED
        # Of "b" nothing is archived, so its entries on the portal stand for it.
        assert shown == [
            ("a", posted, False),
            ("a", posted, False),
            ("a", unconfirmed, True),
            ("b", posted, False),
            ("b", posted, False),
        ]

    Desk(tmp_path, portal).run(scenario)


# --- Without the portal --------------------------------------------------------------------


def maintenance(desk: Desk) -> None:
    desk.portal.maintenance = True


def connection_lost(desk: Desk) -> None:
    desk.portal.fail_next_with = httpx2.ConnectError("marker-secret")


def sessions_fail(desk: Desk) -> None:
    desk.portal.expire_session()
    desk.portal.sessions_never_work = True


def password_changed(desk: Desk) -> None:
    desk.portal.expire_session()
    desk.portal.password = "another"


@pytest.mark.parametrize(
    ("trouble", "reason"),
    [
        (maintenance, ErrorCode.PORTAL_UNAVAILABLE),
        (connection_lost, ErrorCode.PORTAL_UNAVAILABLE),
        (sessions_fail, ErrorCode.PORTAL_SESSION_FAILED),
        (password_changed, ErrorCode.LOGIN_STOPPED),
    ],
)
def test_the_archive_answers_with_the_reason_when_the_portal_does_not(
    tmp_path: Path, trouble: Callable[[Desk], None], reason: ErrorCode
) -> None:
    portal = FakePortal([FakeNotice("a"), FakeNotice("b")])

    async def scenario(desk: Desk) -> None:
        first = await desk.service.list_notices(ListQuery())
        keep_body(desk, "a")
        trouble(desk)
        result = await desk.service.list_notices(ListQuery())
        assert result.portal.status is PortalStatus.STALE
        assert result.portal.reason is reason
        assert result.portal.list_checked_at == first.portal.list_checked_at
        assert [(n.title, n.archived) for n in result.notices] == [("a", True), ("b", False)]

    Desk(tmp_path, portal).run(scenario)


def test_nothing_is_known_before_the_first_check(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a")])
    portal.maintenance = True

    async def scenario(desk: Desk) -> None:
        result = await desk.service.list_notices(ListQuery())
        assert (result.total, result.portal.list_checked_at) == (0, None)
        assert result.portal.reason is ErrorCode.PORTAL_UNAVAILABLE

    Desk(tmp_path, portal).run(scenario)


def test_the_hourly_limit_leaves_the_archive_and_tells_when_it_ends(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a")])

    async def scenario(desk: Desk) -> None:
        started = desk.clock.now()
        for _ in range(9):
            await desk.service.list_notices(ListQuery())
        assert len(portal.requests) == 20
        before = desk.clock.elapsed
        result = await desk.service.list_notices(ListQuery())
        assert result.portal.status is PortalStatus.STALE
        assert result.portal.reason is ErrorCode.HOURLY_LIMIT
        assert result.portal.available_at == started + timedelta(hours=1)
        assert titles(result) == ["a"]
        assert len(portal.requests) == 20
        assert desk.clock.elapsed == before  # nobody waits for a portal that must not be used

    Desk(tmp_path, portal, per_hour=20).run(scenario)


def test_a_session_that_expires_while_the_list_is_read_is_renewed_once(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice(f"n{n}") for n in range(20)])

    def expire_before_the_tab(request: httpx2.Request) -> None:
        if b"tabChange" in request.content:
            portal.before_answer = None
            portal.expire_session()

    async def scenario(desk: Desk) -> None:
        portal.before_answer = expire_before_the_tab
        result = await desk.service.list_notices(ListQuery())
        assert (result.portal.status, result.total) == (PortalStatus.CURRENT, 20)
        assert portal.login_attempts == 2

    Desk(tmp_path, portal).run(scenario)


def test_a_catalog_that_cannot_be_written_does_not_hide_the_portal(tmp_path: Path) -> None:
    portal = FakePortal(
        [FakeNotice("known", unread=False), FakeNotice("gone", "text"), FakeNotice("t")]
    )

    async def scenario(desk: Desk) -> None:
        known, gone, twin = (await desk.service.list_notices(ListQuery())).notices
        await desk.service.get_notices(NoticeQuery((gone.id, twin.id)))
        portal.notices[:] = [FakeNotice("known", attention=True), FakeNotice("new")]
        portal.notices += [FakeNotice("t"), FakeNotice("t")]
        desk.archive._db.execute("PRAGMA query_only = ON")  # pyright: ignore[reportPrivateUsage]
        result = await desk.service.list_notices(ListQuery())
        assert result.portal.status is PortalStatus.CURRENT
        assert by_title(result)["known"].id == known.id
        assert by_title(result)["new"].id.startswith("p-")
        assert (by_title(result)["known"].unread, by_title(result)["known"].attention) == (
            True,
        ) * 2
        assert by_title(result)["gone"].posting_status is PostingStatus.REMOVED
        [old] = [notice for notice in result.notices if notice.id == twin.id]
        assert old.posting_status is PostingStatus.UNCONFIRMED  # it could be either of the two

    Desk(tmp_path, portal).run(scenario)


# --- Shared checks -------------------------------------------------------------------------


def test_calls_at_the_same_time_share_one_check(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a"), FakeNotice("b", unread=False)])

    async def scenario(desk: Desk) -> None:
        everything, unread = await asyncio.gather(
            desk.service.list_notices(ListQuery()),
            desk.service.list_notices(ListQuery(unread_only=True)),
        )
        assert (titles(everything), titles(unread)) == (["a", "b"], ["a"])
        sent = len(portal.requests)
        assert sent == 4  # login page, login, top page, list
        await desk.service.list_notices(ListQuery())
        assert len(portal.requests) > sent

    Desk(tmp_path, portal).run(scenario)


def test_a_cancelled_call_does_not_take_the_shared_check_away(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a")])

    async def scenario(desk: Desk) -> None:
        started = asyncio.Event()
        portal.before_answer = lambda _: started.set()
        first = asyncio.create_task(desk.service.list_notices(ListQuery()))
        second = asyncio.create_task(desk.service.list_notices(ListQuery()))
        await started.wait()
        first.cancel()
        assert titles(await second) == ["a"]
        assert first.cancelled()

    Desk(tmp_path, portal).run(scenario)


# --- Filters and parts ---------------------------------------------------------------------


def test_only_notices_that_meet_all_conditions_are_returned(tmp_path: Path) -> None:
    portal = FakePortal(
        [
            FakeNotice("Exam ＡＢＣ"),
            FakeNotice("exam abc", unread=False),
            FakeNotice("other"),
            FakeNotice("exam gone"),
        ]
    )

    async def scenario(desk: Desk) -> None:
        async def found(query: ListQuery) -> list[str]:
            result = await desk.service.list_notices(query)
            assert result.total == len(result.notices)
            return titles(result)

        await desk.service.list_notices(ListQuery())
        keep_body(desk, "exam gone")
        portal.notices.pop()
        assert await found(ListQuery(title_contains="exam")) == [
            "Exam ＡＢＣ",
            "exam abc",
            "exam gone",
        ]
        assert await found(ListQuery(title_contains="EXAM abc")) == ["Exam ＡＢＣ", "exam abc"]
        assert await found(ListQuery(title_contains="exam", unread_only=True)) == [
            "Exam ＡＢＣ",
            "exam gone",
        ]
        assert await found(ListQuery(posting="removed")) == ["exam gone"]
        assert await found(ListQuery(title_contains="exam", posting="posted")) == [
            "Exam ＡＢＣ",
            "exam abc",
        ]

    Desk(tmp_path, portal).run(scenario)


def test_further_parts_come_from_the_same_list_without_the_portal(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice(f"n{n}") for n in range(5)])

    async def scenario(desk: Desk) -> None:
        part = await desk.service.list_notices(ListQuery(limit=2))
        sent = len(portal.requests)
        portal.notices = []
        seen = titles(part)
        checked_at = part.portal.list_checked_at
        while part.next_cursor:
            desk.clock.elapsed += 60
            part = await desk.service.list_notices(ListQuery(cursor=part.next_cursor))
            assert (part.total, part.portal.list_checked_at) == (5, checked_at)
            assert len(part.notices) <= 2
            seen += titles(part)
        assert seen == [f"n{n}" for n in range(5)]
        assert len(portal.requests) == sent

    Desk(tmp_path, portal).run(scenario)


def test_an_outdated_or_unknown_position_asks_for_a_new_list(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice(f"n{n}") for n in range(3)])

    async def scenario(desk: Desk) -> None:
        async def refused(cursor: str) -> None:
            with pytest.raises(CursorExpired, match="without a cursor"):
                await desk.service.list_notices(ListQuery(cursor=cursor))

        cursor = (await desk.service.list_notices(ListQuery(limit=2))).next_cursor
        assert cursor
        snapshot = cursor.rpartition(".")[0]
        for wrong in (
            "",
            "x",
            "x.2",
            "9" * 5000,
            f"{snapshot}.{'9' * 5000}",
            f"{snapshot}.",
            f"{snapshot}.-1",
            f"{snapshot}.99",
        ):
            await refused(wrong)
        await desk.service.list_notices(ListQuery(cursor=cursor))
        desk.clock.elapsed += 30 * 60
        await refused(cursor)

        cursor = (await desk.service.list_notices(ListQuery(limit=2))).next_cursor
        assert cursor
        for _ in range(8):
            await desk.service.list_notices(ListQuery(limit=2))
        await refused(cursor)

    Desk(tmp_path, portal).run(scenario)


def test_senseless_arguments_never_reach_the_portal(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a")])

    async def scenario(desk: Desk) -> None:
        with pytest.raises(InvalidArguments, match="limit"):
            await desk.service.list_notices(ListQuery(limit=0))
        with pytest.raises(InvalidArguments, match="cursor"):
            await desk.service.list_notices(ListQuery(cursor="x.1", unread_only=True))
        assert portal.requests == []

    Desk(tmp_path, portal).run(scenario)


def test_the_list_survives_a_restart(tmp_path: Path) -> None:
    portal, clock = FakePortal([FakeNotice("a")]), FakeClock()
    ids: list[str] = []

    async def scenario(desk: Desk) -> None:
        ids.extend(n.id for n in (await desk.service.list_notices(ListQuery())).notices)
        keep_body(desk, "a")

    Desk(tmp_path, portal, clock=clock).run(scenario)
    portal.maintenance = True
    Desk(tmp_path, portal, clock=clock).run(scenario)
    assert len(ids) == 2
    assert ids[0] == ids[1]
