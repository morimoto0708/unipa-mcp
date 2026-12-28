from dataclasses import replace

import httpx2
import pytest
from fake_portal import FakeNotice, FakePortal
from support import Bench, run

from notices_mcp.board import NoticeBoard, UnreadMode
from notices_mcp.models import (
    CallContext,
    IdentityMismatch,
    IdentityUnconfirmed,
    ListEntry,
    PortalUnavailable,
    SessionExpired,
    UnreadNotRestored,
    UnreadProtected,
)


def titles(entries: tuple[ListEntry, ...]) -> list[str]:
    return [entry.title for entry in entries]


def unread(portal: FakePortal) -> list[bool]:
    return [notice.unread for notice in portal.notices]


def sources(portal: FakePortal) -> list[str]:
    """The components that partial requests came from, in order."""
    names = [request.fields.get("javax.faces.source") for request in portal.requests]
    return [name for name in names if name]


async def read(board: NoticeBoard, entry: ListEntry, call: CallContext) -> list[bytes]:
    detail = await board.open(entry, call)
    files: list[bytes] = []
    for link in detail.attachments:
        async with board.download(link, call) as stream:
            files.append(b"".join([chunk async for chunk in stream.chunks()]))
    return files


def test_the_whole_list_is_fetched_and_no_state_changes() -> None:
    notices = [FakeNotice(f"n{n}", unread=n % 2 == 0, flagged=n % 3 == 0) for n in range(40)]
    portal = FakePortal(notices)
    states = [(notice.unread, notice.flagged) for notice in notices]

    async def scenario(bench: Bench) -> None:
        for _ in range(2):
            found = await NoticeBoard(bench.session).fetch_list(bench.call())
            assert found.complete
            assert titles(found.entries) == [f"n{n}" for n in range(40)]
            assert [entry.unread for entry in found.entries] == [state[0] for state in states]

    run(Bench(portal), scenario)
    assert [(notice.unread, notice.flagged) for notice in portal.notices] == states


def test_a_list_that_cannot_be_shown_whole_is_incomplete() -> None:
    portal = FakePortal([FakeNotice(f"n{n}") for n in range(16)])
    portal.show_all_works = False

    async def scenario(bench: Bench) -> None:
        found = await NoticeBoard(bench.session).fetch_list(bench.call())
        assert (len(found.entries), found.complete) == (15, False)

    run(Bench(portal), scenario)


def test_notices_are_opened_downloaded_and_made_unread_again() -> None:
    portal = FakePortal(
        [
            FakeNotice("a", body="<p>一<br>二</p>", attachments={"1.pdf": b"1", "2.pdf": b"22"}),
            FakeNotice("b", unread=False),
            FakeNotice("c", attachments={"3.pdf": b"333"}),
        ]
    )

    async def scenario(bench: Bench) -> None:
        board, call = NoticeBoard(bench.session), bench.call()
        a, _, c = (await board.fetch_list(call)).entries
        detail = await board.open(a, call)
        assert (detail.title, detail.body_text) == ("a", "一\n二")
        assert await read(board, a, call) == [b"1", b"22"]
        assert await read(board, c, call) == [b"333"]
        assert unread(portal) == [False, False, False]
        before = len(portal.requests)
        await board.restore_unread(a, call)
        fetched = len(portal.requests)
        await board.restore_unread(c, call)
        assert unread(portal) == [True, False, True]
        assert len(portal.requests) - fetched == 1  # one fresh list serves all restorations
        assert fetched - before == 3  # top page, list, toggle
        await board.restore_unread(c, call)  # nothing is left to do
        assert len(portal.requests) - fetched == 1

    run(Bench(portal), scenario)
    allowed = ("funcForm:open:", "bsd00702:ch:j_idt514", "pkx02201:ch:appendList:")
    toggles = ["funcForm:unread:0", "funcForm:unread:2"]
    assert [name for name in sources(portal) if not name.startswith(allowed)] == toggles


def test_a_notice_that_was_read_before_is_never_marked_as_unread() -> None:
    portal = FakePortal([FakeNotice("a", unread=False)])

    async def scenario(bench: Bench) -> None:
        board, call = NoticeBoard(bench.session), bench.call()
        [entry] = (await board.fetch_list(call)).entries
        await board.open(entry, call)
        with pytest.raises(ValueError, match="read before"):
            await board.restore_unread(entry, call)
        # The journal knows better if an earlier call opened the notice and was cut off.
        await board.restore_unread(replace(entry, unread=True), call)

    run(Bench(portal), scenario)
    assert unread(portal) == [True]


def test_new_notices_on_top_do_not_lead_to_the_wrong_one() -> None:
    twin = FakeNotice("twin", body="second")
    portal = FakePortal([FakeNotice("a"), FakeNotice("twin", body="first"), twin, FakeNotice("z")])

    async def scenario(bench: Bench) -> None:
        board, call = NoticeBoard(bench.session), bench.call()
        _, _, entry, last = (await board.fetch_list(call)).entries
        assert (await board.open(entry, call)).body_text == "second"
        portal.notices.insert(0, FakeNotice("new", unread=False))
        await board.restore_unread(entry, call)
        assert unread(portal) == [False, True, True, True, True]
        assert (await board.open(last, call)).title == "z"
        await board.restore_unread(last, call)

    run(Bench(portal), scenario)
    assert unread(portal) == [False, True, True, True, True]


def test_the_wrong_notice_is_withheld_and_can_be_made_unread_again() -> None:
    portal = FakePortal([FakeNotice("a"), FakeNotice("b")])

    async def scenario(bench: Bench) -> None:
        board, call = NoticeBoard(bench.session), bench.call()
        a, b = (await board.fetch_list(call)).entries
        portal.notices.reverse()
        with pytest.raises(IdentityMismatch) as caught:
            await board.open(a, call)
        assert caught.value.affected == (b,)
        assert unread(portal) == [False, True]
        await board.restore_unread(b, call)

    run(Bench(portal), scenario)
    assert unread(portal) == [True, True]


def test_a_new_notice_with_the_same_title_is_told_apart_by_its_date() -> None:
    portal = FakePortal([FakeNotice("weekly", "old", posted_on="2026/03/25")])

    async def scenario(bench: Bench) -> None:
        board, call = NoticeBoard(bench.session), bench.call()
        [old] = (await board.fetch_list(call)).entries
        portal.notices.insert(0, FakeNotice("weekly", "new"))
        with pytest.raises(IdentityMismatch):
            await board.open(old, call)

    run(Bench(portal), scenario)


def test_only_notices_that_were_unread_count_as_affected() -> None:
    portal = FakePortal([FakeNotice("a"), FakeNotice("b", unread=False)])

    async def scenario(bench: Bench) -> None:
        board, call = NoticeBoard(bench.session), bench.call()
        a, _ = (await board.fetch_list(call)).entries
        portal.notices.reverse()
        with pytest.raises(IdentityMismatch, match="may be marked as read") as caught:
            await board.open(a, call)
        assert caught.value.affected == ()

    run(Bench(portal), scenario)


def test_after_a_failed_refresh_nothing_is_opened_from_the_old_list() -> None:
    portal = FakePortal([FakeNotice(f"n{n}") for n in range(16)])

    def fail(request: httpx2.Request) -> None:
        if b"tabChange" in request.content:
            portal.before_answer = None
            raise httpx2.ReadTimeout("marker")

    async def scenario(bench: Bench) -> None:
        board, call = NoticeBoard(bench.session), bench.call()
        first, *_ = (await board.fetch_list(call)).entries
        portal.before_answer = fail
        with pytest.raises(PortalUnavailable):
            await board.fetch_list(call)
        with pytest.raises(IdentityUnconfirmed):
            await board.open(first, call)

    run(Bench(portal), scenario)
    assert all(unread(portal))


def test_a_notice_that_cannot_be_found_again_is_reported() -> None:
    portal = FakePortal([FakeNotice("a"), FakeNotice("twin"), FakeNotice("twin")])

    async def scenario(bench: Bench) -> None:
        board, call = NoticeBoard(bench.session), bench.call()
        a, twin, _ = (await board.fetch_list(call)).entries
        await board.open(twin, call)
        del portal.notices[2]
        with pytest.raises(UnreadNotRestored):
            await board.restore_unread(twin, call)
        with pytest.raises(IdentityUnconfirmed):
            await board.open(twin, call)
        assert (await board.open(a, call)).title == "a"

    run(Bench(portal), scenario)


def test_a_toggle_without_effect_is_reported() -> None:
    portal = FakePortal([FakeNotice("a")])
    portal.unread_toggle_works = False

    async def scenario(bench: Bench) -> None:
        board, call = NoticeBoard(bench.session), bench.call()
        [entry] = (await board.fetch_list(call)).entries
        await board.open(entry, call)
        with pytest.raises(UnreadNotRestored):
            await board.restore_unread(entry, call)

    run(Bench(portal), scenario)


def test_without_a_way_to_restore_unread_notices_stay_closed() -> None:
    portal = FakePortal([FakeNotice("a"), FakeNotice("b", unread=False)])

    async def scenario(bench: Bench) -> None:
        board, call = NoticeBoard(bench.session, UnreadMode.UNAVAILABLE), bench.call()
        a, b = (await board.fetch_list(call)).entries
        with pytest.raises(UnreadProtected):
            await board.open(a, call)
        assert (await board.open(b, call)).title == "b"

    run(Bench(portal), scenario)
    assert unread(portal) == [True, False]


def test_only_files_of_the_open_notice_can_be_downloaded() -> None:
    portal = FakePortal([FakeNotice(name, attachments={"x": name.encode()}) for name in "ab"])

    async def scenario(bench: Bench) -> None:
        board, call = NoticeBoard(bench.session), bench.call()
        a, b = (await board.fetch_list(call)).entries
        [old] = (await board.open(a, call)).attachments
        await board.open(b, call)
        with pytest.raises(ValueError, match="open notice"):
            async with board.download(old, call):
                pass

    run(Bench(portal), scenario)


def test_an_interrupted_opening_can_still_be_restored() -> None:
    portal = FakePortal([FakeNotice("a")])

    def interrupt(request: httpx2.Request) -> None:
        if b"source=funcForm%3Aopen" in request.content:
            portal.before_answer = None
            portal.notices[0].unread = False  # the portal got the request, its answer got lost
            raise httpx2.ReadTimeout("marker")

    async def scenario(bench: Bench) -> None:
        board, call = NoticeBoard(bench.session), bench.call()
        [entry] = (await board.fetch_list(call)).entries
        portal.before_answer = interrupt
        with pytest.raises(PortalUnavailable):
            await board.open(entry, call)
        await board.restore_unread(entry, call)

    run(Bench(portal), scenario)
    assert unread(portal) == [True]


def test_nothing_can_be_opened_without_a_list() -> None:
    portal = FakePortal([FakeNotice("a")])

    async def scenario(bench: Bench) -> None:
        call = bench.call()
        [entry] = (await NoticeBoard(bench.session).fetch_list(call)).entries
        with pytest.raises(ValueError, match="list"):
            await NoticeBoard(bench.session).open(entry, call)

    run(Bench(portal), scenario)


def test_after_a_failed_file_the_notice_must_be_opened_from_a_new_list() -> None:
    portal = FakePortal([FakeNotice("a", unread=False, attachments={"x": b"1", "y": b"22"})])

    def send_a_page_instead(request: httpx2.Request) -> None:
        if b"appendList%3A0%3Aj_idt532" in request.content:
            portal.before_answer = None
            for session in portal._sessions.values():  # pyright: ignore[reportPrivateUsage]
                session.prepared = ""

    async def scenario(bench: Bench) -> None:
        board, call = NoticeBoard(bench.session), bench.call()
        [entry] = (await board.fetch_list(call)).entries
        x, y = (await board.open(entry, call)).attachments
        portal.before_answer = send_a_page_instead
        with pytest.raises(PortalUnavailable):
            async with board.download(x, call):
                pass
        sent = len(portal.requests)
        with pytest.raises(SessionExpired):
            async with board.download(y, call):
                pass
        with pytest.raises(SessionExpired):
            await board.open(entry, call)
        assert len(portal.requests) == sent  # the old page is of no use, so nothing is sent
        [entry] = (await board.fetch_list(call)).entries
        assert await read(board, entry, call) == [b"1", b"22"]
        assert portal.login_attempts == 1

    run(Bench(portal), scenario)
