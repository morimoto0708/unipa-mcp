"""Notices that were unread are unread again, whatever happens to the call."""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx2
import pytest
from fake_portal import FakeNotice, FakePortal
from support import Desk, FakeClock, before_request, failures, listed, opened, texts

from notices_mcp.archive import Archive, VersionDraft
from notices_mcp.models import ErrorCode
from notices_mcp.service import ListQuery, NoticeQuery

NOT_RESTORED = ErrorCode.UNREAD_NOT_RESTORED
OPENING = "source=funcForm%3Aopen"
TOGGLE = "source=funcForm%3Aunread"


def unread(portal: FakePortal) -> list[bool]:
    return [notice.unread for notice in portal.notices]


def toggled(portal: FakePortal) -> list[str]:
    names = [request.fields.get("javax.faces.source", "") for request in portal.requests]
    return [name for name in names if name.startswith("funcForm:unread:")]


def test_fetched_notices_are_unread_again_and_others_untouched(tmp_path: Path) -> None:
    portal = FakePortal(
        [
            FakeNotice("a", "one", attachments={"f": b"1"}),
            FakeNotice("b", "two", unread=False),
            FakeNotice("c", "three"),
            FakeNotice("d"),
        ]
    )

    async def scenario(desk: Desk) -> None:
        a, b, c, _ = await listed(desk)
        result = await desk.service.get_notices(NoticeQuery((a, b, c)))
        assert (result.failures, texts(result)) == ((), ["one", "two", "three"])
        assert unread(portal) == [True, False, True, True]
        assert toggled(portal) == ["funcForm:unread:0", "funcForm:unread:2"]
        assert desk.archive.journal() == []
        result = await desk.service.list_notices(ListQuery())
        assert [notice.unread for notice in result.notices] == [True, False, True, True]

    Desk(tmp_path, portal).run(scenario)
    sources = {request.fields.get("javax.faces.source", "") for request in portal.requests}
    expected = ("funcForm:open:", "funcForm:unread:", "bsd00702:ch:", "pkx02201:ch:appendList:")
    assert all(not source or source.startswith(expected) for source in sources)


def test_only_the_opened_one_of_like_notices_becomes_unread(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("twin", "one", unread=False), FakeNotice("twin", "two")])

    async def scenario(desk: Desk) -> None:
        first, second = await listed(desk)
        result = await desk.service.get_notices(NoticeQuery((second, first)))
        assert (result.failures, texts(result)) == ((), ["two", "one"])

    Desk(tmp_path, portal).run(scenario)
    assert unread(portal) == [False, True]


@pytest.mark.parametrize("moment", [OPENING, "appendList%3A0%3Aj_idt532", TOGGLE])
def test_a_cancelled_call_is_finished_all_the_same(tmp_path: Path, moment: str) -> None:
    portal = FakePortal([FakeNotice("a", "text", attachments={"f": b"1"})])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        reached = asyncio.Event()
        before_request(portal, moment, reached.set)
        call = asyncio.create_task(desk.service.get_notices(NoticeQuery((a,))))
        await reached.wait()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        await desk.service.finish()
        assert unread(portal) == [True]
        assert desk.archive.journal() == []
        assert desk.archive.version(a)

    Desk(tmp_path, portal).run(scenario)


def test_a_failed_restoration_is_reported_and_repeated_by_the_next_call(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", "one"), FakeNotice("t", "two"), FakeNotice("t")])

    async def scenario(desk: Desk) -> None:
        a, twin, _ = await listed(desk)
        portal.unread_toggle_works = False
        result = await desk.service.get_notices(NoticeQuery((a, twin)))
        assert texts(result) == ["one", "two"]
        assert failures(result) == [(a, NOT_RESTORED), (twin, NOT_RESTORED)]
        assert unread(portal) == [False, False, True]

        # What is archived needs no portal, so nothing can be tried again.
        assert (await desk.service.get_notices(NoticeQuery((a,)))).failures == ()
        still = await desk.service.list_notices(ListQuery())
        assert [failure.code for failure in still.failures] == [NOT_RESTORED] * 2

        portal.unread_toggle_works = True
        healed = await desk.service.list_notices(ListQuery())
        assert healed.failures == ()
        assert [notice.unread for notice in healed.notices if notice.id == a] == [True]
        assert unread(portal) == [True, True, True]
        assert desk.archive.journal() == []

    Desk(tmp_path, portal).run(scenario)


def lose_connection(portal: FakePortal) -> None:
    portal.fail_next_with = httpx2.ConnectError("")


def test_a_portal_that_is_lost_before_the_restoration_is_reported(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", "text")])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        before_request(portal, TOGGLE, lambda: lose_connection(portal))
        result = await desk.service.get_notices(NoticeQuery((a,)))
        assert texts(result) == ["text"]
        assert failures(result) == [(a, NOT_RESTORED)]
        await listed(desk)
        assert unread(portal) == [True]

    Desk(tmp_path, portal).run(scenario)


def test_a_session_that_expires_before_the_restoration_is_renewed(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", "text")])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        before_request(portal, TOGGLE, portal.expire_session)
        result = await desk.service.get_notices(NoticeQuery((a,)))
        assert (result.failures, texts(result)) == ((), ["text"])
        assert unread(portal) == [True]

    Desk(tmp_path, portal).run(scenario)


def test_an_unexpected_error_does_not_prevent_the_restoration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    portal = FakePortal([FakeNotice("a")])

    def fail(archive: Archive, notice_id: str, draft: VersionDraft) -> None:
        raise RuntimeError("marker-secret")

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        monkeypatch.setattr(Archive, "save_version", fail)
        with pytest.raises(RuntimeError):
            await desk.service.get_notices(NoticeQuery((a,)))
        assert unread(portal) == [True]

    Desk(tmp_path, portal).run(scenario)
    assert "RuntimeError" in caplog.text
    assert "marker" not in caplog.text


def test_a_notice_opened_by_mistake_becomes_unread_again(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a"), FakeNotice("b"), FakeNotice("c", unread=False)])

    async def scenario(desk: Desk) -> None:
        _, b, _ = await listed(desk)
        # The list moves by one just before the portal opens the second entry.
        before_request(portal, OPENING, lambda: portal.notices.insert(0, FakeNotice("new")))
        result = await desk.service.get_notices(NoticeQuery((b,)))
        assert failures(result) == [(b, ErrorCode.IDENTITY_MISMATCH)]

    Desk(tmp_path, portal).run(scenario)
    assert unread(portal) == [True, True, True, False]


def test_a_notice_that_is_removed_meanwhile_needs_no_restoration(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", "text"), FakeNotice("b", unread=False)])

    async def scenario(desk: Desk) -> None:
        a, _ = await listed(desk)

        def remove_before_the_next_list() -> None:
            before_request(portal, "headerForm%3Alogo", lambda: portal.notices.pop(0))

        before_request(portal, OPENING, remove_before_the_next_list)
        result = await desk.service.get_notices(NoticeQuery((a,)))
        assert (result.failures, texts(result)) == ((), ["text"])
        assert desk.archive.journal() == []

    Desk(tmp_path, portal).run(scenario)
    assert unread(portal) == [False]


def test_the_intention_is_kept_in_memory_if_it_cannot_be_written(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", "text")])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        desk.archive._db.execute("PRAGMA query_only = ON")  # pyright: ignore[reportPrivateUsage]
        result = await desk.service.get_notices(NoticeQuery((a,)))
        assert (result.failures, texts(result)) == ((), ["text"])
        assert unread(portal) == [True]

    Desk(tmp_path, portal).run(scenario)


# --- After a crash -------------------------------------------------------------------------


FILE = {"f": b"1"}


def kill_while_open(directory: Path, portal: FakePortal, clock: FakeClock) -> None:
    """End the process when the first notice is open, before it asks for the notice's files."""

    async def scenario(desk: Desk) -> None:
        first = (await listed(desk))[0]
        reached = asyncio.Event()
        before_request(portal, "ch%3Aj_idt514", reached.set)
        call = asyncio.create_task(desk.service.get_notices(NoticeQuery((first,))))
        await reached.wait()
        call.cancel()
        for task in asyncio.all_tasks() - {asyncio.current_task()}:
            task.cancel()
        await desk.service.finish()

    Desk(directory, portal, clock=clock).run(scenario)
    assert not portal.notices[0].unread


async def at_startup(desk: Desk) -> None:
    desk.service.restore_leftovers()
    await desk.service.finish()


async def with_the_first_call(desk: Desk) -> None:
    result = await desk.service.list_notices(ListQuery())
    assert result.failures == ()
    assert result.notices[0].unread


@pytest.mark.parametrize("recover", [at_startup, with_the_first_call])
def test_a_killed_process_restores_after_the_restart(
    tmp_path: Path, recover: Callable[[Desk], Awaitable[None]]
) -> None:
    portal, clock = FakePortal(), FakeClock()
    portal.notices = [FakeNotice("a", attachments=FILE), FakeNotice("b", unread=False)]
    kill_while_open(tmp_path, portal, clock)

    async def scenario(desk: Desk) -> None:
        assert len(desk.archive.journal()) == 1
        await recover(desk)
        assert unread(portal) == [True, False]
        assert desk.archive.journal() == []

    Desk(tmp_path, portal, clock=clock).run(scenario)


def test_nothing_is_sent_at_startup_if_nothing_is_left(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a")])
    Desk(tmp_path, portal).run(at_startup)
    assert portal.requests == []


def test_after_a_crash_only_the_opened_one_of_like_notices_is_restored(tmp_path: Path) -> None:
    portal, clock = FakePortal(), FakeClock()
    portal.notices = [FakeNotice("t", attachments=FILE), FakeNotice("t")]
    kill_while_open(tmp_path, portal, clock)
    portal.notices[1].unread = False  # the Student reads the other one meanwhile

    async def scenario(desk: Desk) -> None:
        assert (await desk.service.list_notices(ListQuery())).failures == ()
        assert unread(portal) == [True, False]
        assert desk.archive.journal() == []

    Desk(tmp_path, portal, clock=clock).run(scenario)
    assert toggled(portal) == ["funcForm:unread:0"]


def test_after_a_crash_nothing_changes_if_like_notices_came_or_went(tmp_path: Path) -> None:
    portal, clock = FakePortal(), FakeClock()
    portal.notices = [FakeNotice("t", attachments=FILE), FakeNotice("t")]
    kill_while_open(tmp_path, portal, clock)
    portal.notices.insert(0, FakeNotice("t"))

    async def scenario(desk: Desk) -> None:
        await at_startup(desk)
        assert portal.requests[-1].fields.get("menuForm:mainMenu_menuid")  # it was looked at
        [failure] = (await desk.service.list_notices(ListQuery())).failures
        assert failure.code is NOT_RESTORED
        assert "same title" in failure.message
        # It is reported once, and later calls do not touch what the Student reads.
        portal.notices[2].unread = False
        assert (await desk.service.list_notices(ListQuery())).failures == ()
        assert unread(portal) == [True, False, False]

    Desk(tmp_path, portal, clock=clock).run(scenario)
    assert toggled(portal) == []
    assert len(opened(portal)) == 1
