"""Notices that were unread are unread again, whatever happens to the call."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path

import httpx2
import pytest
from fake_portal import FakeNotice, FakePortal
from support import (
    Desk,
    FakeClock,
    before_request,
    failures,
    listed,
    opened,
    slow_down,
    texts,
)

from notices_mcp.archive import Archive, VersionDraft
from notices_mcp.board import NoticeBoard
from notices_mcp.models import ErrorCode, HourlyLimitReached
from notices_mcp.service import ListQuery, NoticeQuery, NoticeService, PortalStatus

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
    if tasks := desk.service._tasks:  # pyright: ignore[reportPrivateUsage]
        await asyncio.wait(tasks)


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


# --- Failures of the restoration itself ----------------------------------------------------


@pytest.mark.parametrize("fault", ["address", "status", "connection", "session"])
def test_a_notice_that_always_fails_does_not_keep_others_from_being_restored(
    tmp_path: Path, fault: str
) -> None:
    portal = FakePortal([FakeNotice("a", "one"), FakeNotice("b", "two"), FakeNotice("c", "three")])

    def fail(request: httpx2.Request) -> None:
        if f"{TOGGLE}%3A0".encode() not in request.content:
            return
        match fault:
            case "address":
                portal.redirect_next_to = "https://elsewhere.example/"
            case "status":
                portal.redirect_next_to = "/uprx/missing"
            case "connection":
                lose_connection(portal)
            case _:
                portal.expire_session()

    async def scenario(desk: Desk) -> None:
        a, b, c = await listed(desk)
        portal.before_answer = fail
        result = await desk.service.get_notices(NoticeQuery((a, b)))
        assert texts(result) == ["one", "two"]
        assert (a, NOT_RESTORED) in failures(result)
        result = await desk.service.get_notices(NoticeQuery((c,)))
        assert texts(result) == ["three"]
        assert failures(result) == [(a, NOT_RESTORED)]
        assert unread(portal) == [False, True, True]
        assert (await desk.service.list_notices(ListQuery())).portal.status is PortalStatus.CURRENT
        portal.before_answer = None
        assert (await desk.service.list_notices(ListQuery())).failures == ()
        assert unread(portal) == [True, True, True]

    Desk(tmp_path, portal).run(scenario)


def test_what_the_portal_showed_as_unread_is_not_changed_again_later(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", "text")])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)

        def close_after_the_toggle(_: httpx2.Request) -> None:
            portal.maintenance = len(toggled(portal)) == 1 and not is_toggle(portal)

        portal.before_answer = close_after_the_toggle
        result = await desk.service.get_notices(NoticeQuery((a,)))
        assert (texts(result), result.failures) == (["text"], ())
        assert unread(portal) == [True]
        assert desk.archive.journal() == []
        portal.before_answer, portal.maintenance = None, False
        portal.notices[0].unread = False  # the Student reads it hours later
        desk.clock.elapsed += 8 * 3600
        assert (await desk.service.list_notices(ListQuery())).failures == ()
        assert unread(portal) == [False]

    Desk(tmp_path, portal).run(scenario)


def is_toggle(portal: FakePortal) -> bool:
    source = portal.requests[-1].fields.get("javax.faces.source", "")
    return source.startswith("funcForm:unread:")


def test_a_notice_that_becomes_read_again_at_once_is_reported(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", "text")])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)

        def forget(_: httpx2.Request) -> None:
            if toggled(portal) and not is_toggle(portal):
                portal.notices[0].unread = False

        portal.before_answer = forget
        result = await desk.service.get_notices(NoticeQuery((a,)))
        assert failures(result) == [(a, NOT_RESTORED)]
        assert len(desk.archive.journal()) == 1

    Desk(tmp_path, portal).run(scenario)


@pytest.mark.parametrize("was_unread", [True, False])
def test_a_new_notice_that_was_opened_by_mistake_becomes_unread_again(
    tmp_path: Path, was_unread: bool
) -> None:
    portal = FakePortal([FakeNotice("a", "one", unread=was_unread), FakeNotice("b", "two")])

    async def scenario(desk: Desk) -> None:
        a, b = await listed(desk)
        before_request(portal, OPENING, lambda: portal.notices.insert(0, FakeNotice("new")))
        result = await desk.service.get_notices(NoticeQuery((a, b)))
        # The next notice is opened from a new list, so it is not mistaken as well.
        assert texts(result) == ["two"]
        assert failures(result) == [(a, ErrorCode.IDENTITY_MISMATCH)]
        assert unread(portal) == [True, was_unread, True]
        assert desk.archive.journal() == []

    Desk(tmp_path, portal).run(scenario)


def test_a_new_notice_that_was_opened_by_mistake_is_reported_until_it_is_restored(
    tmp_path: Path,
) -> None:
    portal = FakePortal([FakeNotice("a", "one", unread=False)])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)

        def add_and_close() -> None:
            portal.notices.insert(0, FakeNotice("new"))
            before_request(
                portal, "headerForm%3Alogo", lambda: setattr(portal, "maintenance", True)
            )

        before_request(portal, OPENING, add_and_close)
        result = await desk.service.get_notices(NoticeQuery((a,)))
        assert failures(result) == [(a, ErrorCode.IDENTITY_MISMATCH), (a, NOT_RESTORED)]
        portal.maintenance = False
        assert (await desk.service.list_notices(ListQuery())).failures == ()
        assert unread(portal) == [True, False]

    Desk(tmp_path, portal).run(scenario)


def test_an_incomplete_list_does_not_end_the_search_for_an_opened_notice(tmp_path: Path) -> None:
    portal, clock = FakePortal(), FakeClock()
    portal.notices = [FakeNotice("t", attachments=FILE)]
    kill_while_open(tmp_path, portal, clock)
    portal.notices[:0] = [FakeNotice(f"n{n}") for n in range(20)]
    portal.show_all_works = False

    async def scenario(desk: Desk) -> None:
        await at_startup(desk)
        assert len(desk.archive.journal()) == 1
        portal.show_all_works = True
        assert (await desk.service.list_notices(ListQuery())).failures == ()
        assert all(unread(portal))

    Desk(tmp_path, portal, clock=clock).run(scenario)


def test_the_restoration_at_startup_waits_for_its_turn(tmp_path: Path) -> None:
    portal, clock = FakePortal(), FakeClock()
    portal.notices = [FakeNotice("a", attachments=FILE)]
    kill_while_open(tmp_path, portal, clock)

    async def scenario(desk: Desk) -> None:
        async with desk.pacer.lane(desk.call().deadline):
            sent = len(portal.requests)
            desk.service.restore_leftovers()
            for _ in range(20):
                await asyncio.sleep(0)
            assert len(portal.requests) == sent
        await desk.service.finish()
        assert unread(portal) == [True]

    Desk(tmp_path, portal, clock=clock).run(scenario)


def test_a_refused_call_does_not_report_what_another_one_has_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    portal = FakePortal([FakeNotice("a", "one"), FakeNotice("b", "two")])

    def refuse(_: NoticeService) -> None:
        raise HourlyLimitReached(FakeClock().now())

    async def scenario(desk: Desk) -> None:
        a, b = await listed(desk)
        reached = asyncio.Event()
        before_request(portal, OPENING, reached.set)
        first = asyncio.create_task(desk.service.get_notices(NoticeQuery((a,))))
        await reached.wait()
        with monkeypatch.context() as patch:
            patch.setattr(NoticeService, "_check_hourly_limit", refuse)
            second = await desk.service.get_notices(NoticeQuery((b,)))
        assert failures(second) == [(b, ErrorCode.HOURLY_LIMIT)]
        assert not first.done()
        assert (await first).failures == ()

    Desk(tmp_path, portal).run(scenario)


@pytest.mark.parametrize("old_unread", [True, False])
def test_a_new_notice_with_a_known_title_becomes_unread_again(
    tmp_path: Path, old_unread: bool
) -> None:
    portal = FakePortal(
        [FakeNotice("a"), FakeNotice("weekly", unread=old_unread, posted_on="2026/03/25")]
    )

    async def scenario(desk: Desk) -> None:
        a, _ = await listed(desk)
        before_request(portal, OPENING, lambda: portal.notices.insert(0, FakeNotice("weekly")))
        result = await desk.service.get_notices(NoticeQuery((a,)))
        assert failures(result) == [(a, ErrorCode.IDENTITY_MISMATCH)]
        assert unread(portal) == [True, True, old_unread]

    Desk(tmp_path, portal).run(scenario)


@pytest.mark.parametrize("old_unread", [True, False])
def test_a_new_notice_with_the_title_of_the_requested_one_is_withheld(
    tmp_path: Path, old_unread: bool
) -> None:
    old = FakeNotice("weekly", "old", unread=old_unread, posted_on="2026/03/25")
    portal = FakePortal([old])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        new = FakeNotice("weekly", "new")
        before_request(portal, OPENING, lambda: portal.notices.insert(0, new))
        result = await desk.service.get_notices(NoticeQuery((a,)))
        assert failures(result) == [(a, ErrorCode.IDENTITY_MISMATCH)]
        assert unread(portal) == [True, old_unread]
        assert desk.archive.journal() == []
        assert texts(await desk.service.get_notices(NoticeQuery((a,)))) == ["old"]
        assert unread(portal) == [True, old_unread]

    Desk(tmp_path, portal).run(scenario)


def test_a_new_one_of_like_notices_that_was_opened_by_mistake_is_reported(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a"), FakeNotice("weekly", unread=False)])

    async def scenario(desk: Desk) -> None:
        a, _ = await listed(desk)
        before_request(portal, OPENING, lambda: portal.notices.insert(0, FakeNotice("weekly")))
        result = await desk.service.get_notices(NoticeQuery((a,)))
        # Nobody can tell which of the two was opened, and the Student has read the other one.
        assert failures(result) == [(a, ErrorCode.IDENTITY_MISMATCH), (a, NOT_RESTORED)]
        assert unread(portal) == [False, True, False]
        assert (await desk.service.list_notices(ListQuery())).failures == ()

    Desk(tmp_path, portal).run(scenario)


def test_a_notice_from_the_hidden_part_of_a_list_is_only_reported(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice(f"n{n}") for n in range(17)])
    portal.show_all_works = False
    hidden = portal.notices[15]
    hidden.unread = False  # the Student has read it

    async def scenario(desk: Desk) -> None:
        last = (await listed(desk))[14]
        before_request(portal, OPENING, lambda: portal.notices.pop(0))
        result = await desk.service.get_notices(NoticeQuery((last,)))
        assert failures(result) == [(last, ErrorCode.IDENTITY_MISMATCH), (last, NOT_RESTORED)]
        assert (await desk.service.list_notices(ListQuery())).failures == ()
        assert not hidden.unread

    Desk(tmp_path, portal).run(scenario)


def test_failing_restorations_do_not_use_up_the_limit(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice(f"n{n}") for n in range(10)])

    def fail(request: httpx2.Request) -> None:
        if TOGGLE.encode() in request.content:
            lose_connection(portal)

    async def scenario(desk: Desk) -> None:
        ids = await listed(desk)
        portal.before_answer = fail
        assert len(failures(await desk.service.get_notices(NoticeQuery(tuple(ids))))) == 10
        for _ in range(3):
            sent, started = len(portal.requests), desk.clock.elapsed
            result = await desk.service.list_notices(ListQuery())
            assert result.portal.status is PortalStatus.CURRENT
            assert len(portal.requests) - sent <= 20
            assert desk.clock.elapsed - started <= 30
        portal.before_answer = None
        assert (await desk.service.list_notices(ListQuery())).failures == ()
        assert all(unread(portal))

    Desk(tmp_path, portal).run(scenario)


def test_a_restoration_that_hangs_does_not_keep_later_calls_from_their_work(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", "one"), FakeNotice("b", "two")])

    async def scenario(desk: Desk) -> None:
        a, b = await listed(desk)
        slow_down(desk, lambda content: 500 if f"{TOGGLE}%3A0".encode() in content else 0.2)
        assert (a, NOT_RESTORED) in failures(await desk.service.get_notices(NoticeQuery((a,))))
        result = await desk.service.get_notices(NoticeQuery((b,)))
        assert (texts(result), failures(result)) == (["two"], [(a, NOT_RESTORED)])
        assert unread(portal) == [False, True]
        listing = await desk.service.list_notices(ListQuery())
        assert listing.portal.status is PortalStatus.CURRENT

    Desk(tmp_path, portal).run(scenario)


@pytest.mark.parametrize("problem", ["no effect", "no connection", "no session", "no answer"])
def test_nothing_unread_is_opened_while_nothing_can_be_made_unread_again(
    tmp_path: Path, problem: str
) -> None:
    portal = FakePortal([FakeNotice(name) for name in "abc"])
    portal.notices.append(FakeNotice("read", "text", unread=False))

    def fail(request: httpx2.Request) -> None:
        if TOGGLE.encode() not in request.content:
            return
        if problem == "no connection":
            lose_connection(portal)
        else:
            portal.expire_session()

    async def scenario(desk: Desk) -> None:
        a, b, c, read = await listed(desk)
        portal.unread_toggle_works = False
        if problem == "no answer":
            slow_down(desk, lambda content: 500 if TOGGLE.encode() in content else 0.2)
        elif problem != "no effect":
            portal.before_answer = fail
        for each in (a, b):  # one alone could have a problem of its own
            assert (each, NOT_RESTORED) in failures(
                await desk.service.get_notices(NoticeQuery((each,)))
            )
        result = await desk.service.get_notices(NoticeQuery((c, read)))
        assert (c, ErrorCode.UNREAD_PROTECTED) in failures(result)
        assert texts(result) == ["text"]
        assert unread(portal) == [False, False, True, False]

        portal.unread_toggle_works = True
        portal.before_answer = None
        await listed(desk)
        assert (await desk.service.get_notices(NoticeQuery((c,)))).failures == ()
        assert unread(portal) == [True, True, True, False]

    Desk(tmp_path, portal).run(scenario)


def test_a_restoration_that_works_ends_the_refusal_for_good(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice(name, name) for name in "abcd"])

    async def scenario(desk: Desk) -> None:
        ids = await listed(desk)
        portal.unread_toggle_works = False
        await desk.service.get_notices(NoticeQuery(tuple(ids[:2])))
        portal.unread_toggle_works = True
        await listed(desk)
        portal.unread_toggle_works = False
        assert failures(await desk.service.get_notices(NoticeQuery((ids[2],)))) == [
            (ids[2], NOT_RESTORED)
        ]
        # This single failure is no reason to refuse the next one.
        assert texts(await desk.service.get_notices(NoticeQuery((ids[3],)))) == ["d"]

    Desk(tmp_path, portal).run(scenario)


def test_unread_notices_are_opened_again_once_nothing_is_left_to_restore(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice(name, name) for name in "abc"])

    async def scenario(desk: Desk) -> None:
        ids = await listed(desk)
        portal.unread_toggle_works = False
        await desk.service.get_notices(NoticeQuery(tuple(ids[:2])))
        for notice in portal.notices:  # the Student has done it
            notice.unread = True
        portal.unread_toggle_works = True
        await listed(desk)
        assert texts(await desk.service.get_notices(NoticeQuery((ids[2],)))) == ["c"]

    Desk(tmp_path, portal).run(scenario)


def test_an_unexpected_error_in_the_restoration_hides_neither_text_nor_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    portal = FakePortal([FakeNotice("a", "text")])

    async def fail(*_: object) -> None:
        raise RuntimeError("marker-secret")

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        with monkeypatch.context() as patch:
            patch.setattr(NoticeBoard, "restore_unread", fail)
            result = await desk.service.get_notices(NoticeQuery((a,)))
            assert (texts(result), failures(result)) == (["text"], [(a, NOT_RESTORED)])
            still = await desk.service.list_notices(ListQuery())
            assert [failure.code for failure in still.failures] == [NOT_RESTORED]
        await listed(desk)
        assert unread(portal) == [True]

    Desk(tmp_path, portal).run(scenario)
    assert "RuntimeError" in caplog.text
    assert "marker-secret" not in caplog.text


# --- Stop of the server --------------------------------------------------------------------


@pytest.mark.parametrize("moment", ["preparing", "waiting", "receiving"])
def test_a_stop_cuts_off_a_download_to_restore_the_notice(tmp_path: Path, moment: str) -> None:
    portal = FakePortal([FakeNotice("a", "text", attachments=FILE), FakeNotice("b")])

    async def scenario(desk: Desk) -> None:
        a, b = await listed(desk)
        reached = asyncio.Event()
        answer = portal.transport()

        class Endless(httpx2.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
                if moment == "preparing" and b"%3Aj_idt531=" in request.content:
                    reached.set()
                    await asyncio.sleep(0.05)
                if b"%3Aj_idt532=" not in request.content:
                    return await answer.handle_async_request(request)
                assert moment != "preparing"
                if moment == "waiting":
                    reached.set()
                    await asyncio.Event().wait()

                async def content() -> AsyncGenerator[bytes]:
                    yield b"part"
                    reached.set()
                    await asyncio.Event().wait()

                headers = {"content-disposition": "attachment"}
                return httpx2.Response(200, headers=headers, content=content())

        desk.session._client._transport = Endless()  # pyright: ignore[reportPrivateUsage]
        call = asyncio.create_task(desk.service.get_notices(NoticeQuery((a, b))))
        await reached.wait()
        desk.clock.elapsed += 30  # long enough to give up a file, if it was not the stop
        desk.service.stop()
        await asyncio.sleep(0)
        await desk.service.finish()
        result = await call
        assert failures(result) == [(a, ErrorCode.NOT_COMPLETED), (b, ErrorCode.NOT_COMPLETED)]
        assert unread(portal) == [True, True]
        assert desk.archive.journal() == []
        assert not any((tmp_path / "cache").iterdir())

    Desk(tmp_path, portal).run(scenario)


def test_calls_that_wait_for_their_turn_do_nothing_after_a_stop(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a"), FakeNotice("b")])

    async def scenario(desk: Desk) -> None:
        a, b = await listed(desk)
        reached = asyncio.Event()
        before_request(portal, OPENING, reached.set)
        first = asyncio.create_task(desk.service.get_notices(NoticeQuery((a,))))
        others = [
            asyncio.create_task(desk.service.get_notices(NoticeQuery((b,)))),
            asyncio.create_task(desk.service.list_notices(ListQuery())),
        ]
        await reached.wait()
        desk.service.stop()
        await first
        sent = len(portal.requests)
        for other in others:
            result = await other
            assert result.portal.reason is ErrorCode.NOT_COMPLETED
        await desk.service.finish()
        assert len(portal.requests) == sent
        assert unread(portal) == [True, True]

    Desk(tmp_path, portal).run(scenario)
