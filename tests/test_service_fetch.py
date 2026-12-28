"""Fetching notices from the portal: identity, updates, and failures of single notices."""

from collections.abc import Callable
from pathlib import Path

import httpx2
import pytest
from fake_portal import FakeNotice, FakePortal
from support import Desk, before_request, failures, listed, opened, texts

from notices_mcp.archive import Limits
from notices_mcp.board import UnreadMode
from notices_mcp.models import AttachmentStatus, Change, ErrorCode, PostingStatus
from notices_mcp.service import NoticeQuery, PortalStatus, Source


def read_notice(
    title: str, body: str = "body", files: dict[str, bytes] | None = None
) -> FakeNotice:
    return FakeNotice(title, body, unread=False, attachments=files or {})


def on_open(portal: FakePortal, number: int, act: Callable[[], object]) -> None:
    before_request(portal, f"source=funcForm%3Aopen%3A{number}", act)


def test_a_new_notice_is_fetched_archived_and_then_served_from_the_archive(tmp_path: Path) -> None:
    files = {"a.pdf": b"%PDF", "b": b"\0\1"}
    portal = FakePortal([read_notice("x"), read_notice("a", "<p>一<br>二</p>", files)])

    async def scenario(desk: Desk) -> None:
        _, a = await listed(desk)
        result = await desk.service.get_notices(NoticeQuery((a,)))
        assert result.failures == ()
        assert result.portal.status is PortalStatus.CURRENT
        [notice] = result.notices
        assert (notice.id, notice.requested_id) == (a, a)
        assert (notice.source, notice.change) == (Source.PORTAL, Change.FIRST_FETCH)
        assert (notice.version, len(notice.versions)) == (1, 1)
        assert notice.posting_status is PostingStatus.POSTED
        content = notice.content
        assert (content.title, content.body_text) == ("a", "一\n二")
        assert (content.sender, content.category) == ("marker-sender", "お知らせ")
        assert content.period.start == "2026/04/01(水) 09:00"
        first, second = content.attachments
        assert (first.file_name, first.media_type, first.size) == ("a.pdf", "application/pdf", 4)
        assert (second.file_name, second.media_type) == ("b", "application/octet-stream")
        assert first.status is second.status is AttachmentStatus.ARCHIVED
        for attachment, data in zip(content.attachments, files.values(), strict=True):
            handle = desk.archive.open_content(attachment.id)
            assert handle
            assert handle.read(0, 100) == data

        sent = len(portal.requests)
        again = await desk.service.get_notices(NoticeQuery((a,)))
        assert again.notices[0].source is Source.ARCHIVE
        assert again.notices[0].content == content
        assert len(portal.requests) == sent

    Desk(tmp_path, portal).run(scenario)


def test_a_forced_fetch_tells_whether_the_notice_has_changed(tmp_path: Path) -> None:
    notice = read_notice("a", "one", {"f": b"1"})
    portal = FakePortal([notice])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        first = (await desk.service.get_notices(NoticeQuery((a,)))).notices[0]

        same = (await desk.service.get_notices(NoticeQuery((a,), force=True))).notices[0]
        assert (same.change, same.version, same.source) == (Change.UNCHANGED, 1, Source.PORTAL)
        assert same.content == first.content  # with the known identifiers of the attachments
        assert same.confirmed_at > first.confirmed_at

        notice.body = "two"
        text = (await desk.service.get_notices(NoticeQuery((a,), force=True))).notices[0]
        assert (text.change, text.version, text.content.body_text) == (Change.UPDATED, 2, "two")
        assert text.id == a

        notice.attachments = {"f": b"2"}
        file = (await desk.service.get_notices(NoticeQuery((a,), force=True))).notices[0]
        assert (file.change, [number for number, _ in file.versions]) == (Change.UPDATED, [1, 2, 3])
        earlier = await desk.service.get_notices(NoticeQuery((a,), version=1))
        assert earlier.notices[0].content == first.content

    Desk(tmp_path, portal).run(scenario)


# --- Which notice it is --------------------------------------------------------------------


def test_like_notices_are_told_apart_by_their_content(tmp_path: Path) -> None:
    portal = FakePortal([read_notice("twin", "one"), read_notice("x"), read_notice("twin", "two")])

    async def scenario(desk: Desk) -> None:
        first, _, second = await listed(desk)
        result = await desk.service.get_notices(NoticeQuery((second, first)))
        assert result.failures == ()
        assert texts(result) == ["two", "one"]
        two, one = result.notices
        assert (two.requested_id, one.requested_id) == (second, first)
        assert two.id.startswith("n-")
        assert one.id.startswith("n-")
        assert two.id != one.id
        assert two.posting_status is PostingStatus.POSTED

        # They stay alike, so the portal is asked again, and the answer is the same.
        again = await desk.service.get_notices(NoticeQuery((first, second)))
        assert [notice.id for notice in again.notices] == [one.id, two.id]
        assert [notice.change for notice in again.notices] == [Change.UNCHANGED] * 2
        # Their permanent identifiers are clear without the portal.
        sent = len(portal.requests)
        stored = await desk.service.get_notices(NoticeQuery((one.id, two.id)))
        assert texts(stored) == ["one", "two"]
        assert len(portal.requests) == sent
        # But which entry of the portal belongs to them is not.
        forced = await desk.service.get_notices(NoticeQuery((one.id,), force=True))
        assert texts(forced) == ["one"]
        assert forced.notices[0].source is Source.ARCHIVE
        assert failures(forced) == [(one.id, ErrorCode.IDENTITY_UNCONFIRMED)]

    Desk(tmp_path, portal).run(scenario)


def test_like_notices_stay_apart_while_nothing_can_be_archived(tmp_path: Path) -> None:
    portal = FakePortal([read_notice("twin", "one"), read_notice("twin", "two")])

    async def scenario(desk: Desk) -> None:
        first, second = await listed(desk)
        one = (await desk.service.get_notices(NoticeQuery((first,)))).notices[0]
        two = (await desk.service.get_notices(NoticeQuery((second,)))).notices[0]
        assert (one.content.body_text, two.content.body_text) == ("one", "two")
        assert (one.version, two.version) == (None, None)
        assert one.id != two.id
        records = len(desk.archive.records())
        again = await desk.service.get_notices(NoticeQuery((first, second)))
        assert [notice.id for notice in again.notices] == [one.id, two.id]
        assert len(desk.archive.records()) == records

    Desk(tmp_path, portal, limits=Limits(archive_bytes=1)).run(scenario)


def test_another_notice_with_a_known_title_does_not_replace_the_old_one(tmp_path: Path) -> None:
    portal = FakePortal([read_notice("a", "old")])

    async def scenario(desk: Desk) -> None:
        [old] = await listed(desk)
        await desk.service.get_notices(NoticeQuery((old,)))
        portal.notices = []
        await listed(desk)
        portal.notices = [read_notice("a", "new")]
        new = (await listed(desk))[0]
        assert new != old
        result = await desk.service.get_notices(NoticeQuery((new, old)))
        assert texts(result) == ["new", "old"]
        assert result.notices[0].id not in (new, old)
        assert result.notices[0].change is Change.FIRST_FETCH

        portal.notices = [read_notice("a", "old")]
        returned = await desk.service.get_notices(NoticeQuery((new,)))
        assert returned.notices[0].id == old

    Desk(tmp_path, portal).run(scenario)


def test_a_notice_that_comes_back_unread_by_anyone_keeps_its_identifier(tmp_path: Path) -> None:
    portal = FakePortal([read_notice("a", "body")])

    async def scenario(desk: Desk) -> None:
        [first] = await listed(desk)
        notices, portal.notices = portal.notices, []
        await listed(desk)
        portal.notices = notices
        [provisional] = await listed(desk)
        result = await desk.service.get_notices(NoticeQuery((provisional,)))
        assert result.notices[0].id == first
        assert await listed(desk) == [first]  # and it is clear from now on
        sent = len(opened(portal))
        again = await desk.service.get_notices(NoticeQuery((provisional,)))
        assert (texts(again), again.notices[0].id) == (["body"], first)
        assert len(opened(portal)) == sent

    Desk(tmp_path, portal).run(scenario)


def test_a_provisional_identifier_is_refused_once_the_like_notices_change(tmp_path: Path) -> None:
    portal = FakePortal([read_notice("twin", "one"), read_notice("twin", "two")])

    async def scenario(desk: Desk) -> None:
        first, _ = await listed(desk)
        portal.notices.insert(0, read_notice("twin", "three"))
        result = await desk.service.get_notices(NoticeQuery((first,)))
        assert result.notices == ()
        assert failures(result) == [(first, ErrorCode.IDENTITY_UNCONFIRMED)]
        assert "list_notices" in result.failures[0].message
        assert opened(portal) == []

    Desk(tmp_path, portal).run(scenario)


def test_content_with_another_title_is_withheld(tmp_path: Path) -> None:
    portal = FakePortal([read_notice("a"), read_notice("b", "wrong"), read_notice("c", "right")])

    async def scenario(desk: Desk) -> None:
        a, b, c = await listed(desk)
        on_open(portal, 0, lambda: portal.notices.insert(0, read_notice("new", "wrong")))
        result = await desk.service.get_notices(NoticeQuery((a,)))
        assert result.notices == ()
        assert failures(result) == [(a, ErrorCode.IDENTITY_MISMATCH)]
        assert desk.archive.version(a) is None
        result = await desk.service.get_notices(NoticeQuery((c, b)))
        assert texts(result) == ["right", "wrong"]

    Desk(tmp_path, portal).run(scenario)


# --- Failures ------------------------------------------------------------------------------


def test_a_removed_notice_is_left_in_the_archive_or_missing_with_a_reason(tmp_path: Path) -> None:
    portal = FakePortal([read_notice("a", "kept"), read_notice("b"), read_notice("c", "there")])

    async def scenario(desk: Desk) -> None:
        a, b, c = await listed(desk)
        await desk.service.get_notices(NoticeQuery((a,)))
        del portal.notices[:2]
        result = await desk.service.get_notices(NoticeQuery((a, b, c), force=True))
        assert texts(result) == ["kept", "there"]
        assert result.notices[0].source is Source.ARCHIVE
        assert result.notices[0].posting_status is PostingStatus.REMOVED
        gone = ErrorCode.NO_LONGER_POSTED
        assert failures(result) == [(a, gone), (b, gone)]
        assert result.portal.status is PortalStatus.CURRENT

    Desk(tmp_path, portal).run(scenario)


def test_an_incomplete_list_does_not_prove_that_a_notice_was_removed(tmp_path: Path) -> None:
    portal = FakePortal([read_notice(f"n{n}") for n in range(20)])

    async def scenario(desk: Desk) -> None:
        ids = await listed(desk)
        portal.show_all_works = False
        result = await desk.service.get_notices(NoticeQuery((ids[0], ids[19])))
        # The hidden part could hold a notice like the first one.
        assert failures(result) == [
            (ids[0], ErrorCode.IDENTITY_UNCONFIRMED),
            (ids[19], ErrorCode.PORTAL_UNAVAILABLE),
        ]
        assert result.portal.status is PortalStatus.STALE
        first = (await listed(desk))[0]
        assert texts(await desk.service.get_notices(NoticeQuery((first,)))) == ["body"]

    Desk(tmp_path, portal).run(scenario)


def test_a_forced_fetch_falls_back_to_the_archive_with_the_reason(tmp_path: Path) -> None:
    portal = FakePortal([read_notice("a", "kept"), read_notice("t"), read_notice("t")])

    async def scenario(desk: Desk) -> None:
        a, twin, _ = await listed(desk)
        await desk.service.get_notices(NoticeQuery((a,)))
        portal.maintenance = True
        result = await desk.service.get_notices(NoticeQuery((twin, a), force=True))
        assert texts(result) == ["kept"]
        assert result.portal.status is PortalStatus.STALE
        assert result.portal.reason is ErrorCode.PORTAL_UNAVAILABLE
        assert failures(result) == [
            (twin, ErrorCode.IDENTITY_UNCONFIRMED),
            (a, ErrorCode.PORTAL_UNAVAILABLE),
        ]

    Desk(tmp_path, portal).run(scenario)


def test_the_hourly_limit_is_reported_without_a_request(tmp_path: Path) -> None:
    portal = FakePortal([read_notice("a")])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        for _ in range(8):
            await listed(desk)
        result = await desk.service.get_notices(NoticeQuery((a,)))
        assert failures(result) == [(a, ErrorCode.HOURLY_LIMIT)]
        assert result.portal.available_at
        assert len(portal.requests) == 20

    Desk(tmp_path, portal, per_hour=20).run(scenario)


def test_one_failing_notice_does_not_stop_the_others(tmp_path: Path) -> None:
    portal = FakePortal([read_notice("a", "one"), read_notice("b", "two"), read_notice("c", "3")])

    def fail() -> None:
        portal.fail_next_with = httpx2.ConnectError("marker-secret")

    async def scenario(desk: Desk) -> None:
        a, b, c = await listed(desk)
        on_open(portal, 1, fail)
        result = await desk.service.get_notices(NoticeQuery((a, b, c)))
        assert texts(result) == ["one", "3"]
        assert failures(result) == [(b, ErrorCode.PORTAL_UNAVAILABLE)]
        assert "marker" not in result.failures[0].message

    Desk(tmp_path, portal).run(scenario)


def test_a_portal_that_fails_again_and_again_is_left_alone(tmp_path: Path) -> None:
    portal = FakePortal([read_notice(f"n{n}") for n in range(8)])

    async def scenario(desk: Desk) -> None:
        ids = await listed(desk)

        def fail_every_opening(request: httpx2.Request) -> None:
            if b"source=funcForm%3Aopen" in request.content:
                portal.fail_next_with = httpx2.ConnectError("")

        portal.before_answer = fail_every_opening
        result = await desk.service.get_notices(NoticeQuery(tuple(ids)))
        assert [failure.id for failure in result.failures] == ids
        assert {code for _, code in failures(result)[2:]} == {ErrorCode.PORTAL_SESSION_FAILED}
        assert len(opened(portal)) == 2
        assert portal.login_attempts == 2

    Desk(tmp_path, portal).run(scenario)


@pytest.mark.parametrize("position", [0, 2])
def test_an_expired_session_is_renewed_once_within_the_call(tmp_path: Path, position: int) -> None:
    portal = FakePortal([read_notice(f"n{n}", f"b{n}", {"f": b"1"}) for n in range(3)])

    async def scenario(desk: Desk) -> None:
        ids = await listed(desk)
        on_open(portal, position, portal.expire_session)
        result = await desk.service.get_notices(NoticeQuery(tuple(ids)))
        assert result.failures == ()
        assert texts(result) == ["b0", "b1", "b2"]
        assert portal.login_attempts == 2

    Desk(tmp_path, portal).run(scenario)


def test_a_file_that_cannot_be_fetched_does_not_hide_the_notice(tmp_path: Path) -> None:
    portal = FakePortal([read_notice("a", "text", {"x": b"1", "y": b"22"})])

    def break_first_file(request: httpx2.Request) -> None:
        if b"appendList%3A0%3Aj_idt532" in request.content:
            for session in portal._sessions.values():  # pyright: ignore[reportPrivateUsage]
                session.prepared = ""  # so the portal sends a page instead

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        portal.before_answer = break_first_file
        result = await desk.service.get_notices(NoticeQuery((a,)))
        assert (result.failures, texts(result)) == ((), ["text"])
        x, y = result.notices[0].content.attachments
        assert (x.status, x.size, x.displayed_size) == (AttachmentStatus.FAILED, None, "1B")
        assert (y.status, y.size) == (AttachmentStatus.ARCHIVED, 2)

    Desk(tmp_path, portal).run(scenario)


def test_what_cannot_be_archived_is_returned_all_the_same(tmp_path: Path) -> None:
    portal = FakePortal([read_notice("a", "text", {"x": b"1"})])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        (tmp_path / "cache").rmdir()
        desk.archive._db.execute("PRAGMA query_only = ON")  # pyright: ignore[reportPrivateUsage]
        result = await desk.service.get_notices(NoticeQuery((a,)))
        [notice] = result.notices
        assert (notice.id, notice.content.body_text) == (a, "text")
        assert (notice.version, notice.change) == (None, Change.FIRST_FETCH)
        assert notice.content.attachments[0].status is AttachmentStatus.FAILED

    Desk(tmp_path, portal).run(scenario)


def test_unread_notices_are_not_opened_if_they_could_not_be_kept_unread(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a"), read_notice("b", "text")])

    async def scenario(desk: Desk) -> None:
        a, b = await listed(desk)
        result = await desk.service.get_notices(NoticeQuery((a, b)))
        assert texts(result) == ["text"]
        assert failures(result) == [(a, ErrorCode.UNREAD_PROTECTED)]
        assert opened(portal) == ["funcForm:open:1"]

    Desk(tmp_path, portal, unread_mode=UnreadMode.UNAVAILABLE).run(scenario)
    assert portal.notices[0].unread


# --- Never the content of another notice ---------------------------------------------------


@pytest.mark.parametrize("archived", [True, False])
def test_a_like_notice_on_an_incomplete_list_is_not_mistaken_for_a_hidden_one(
    tmp_path: Path, archived: bool
) -> None:
    portal = FakePortal([*(read_notice(f"n{n}") for n in range(20)), read_notice("t", "old")])

    async def scenario(desk: Desk) -> None:
        old = (await listed(desk))[-1]
        if archived:
            await desk.service.get_notices(NoticeQuery((old,)))
        portal.notices.insert(0, read_notice("t", "new"))
        portal.show_all_works = False
        first = (await listed(desk))[0]
        assert first != old
        result = await desk.service.get_notices(NoticeQuery((first,)))
        assert texts(result) == ["new"]
        new = result.notices[0].id
        assert new != old
        result = await desk.service.get_notices(NoticeQuery((old,), force=True))
        assert failures(result) == [(old, ErrorCode.IDENTITY_UNCONFIRMED)]
        assert texts(result) == (["old"] if archived else [])

        portal.show_all_works = True
        del portal.notices[0]
        [last] = [each for each in await listed(desk) if each.startswith("p-")]
        result = await desk.service.get_notices(NoticeQuery((last,)))
        assert texts(result) == ["old"]
        assert result.notices[0].id != new

    Desk(tmp_path, portal).run(scenario)


def test_a_short_incomplete_list_does_not_make_known_notices_uncertain(tmp_path: Path) -> None:
    portal = FakePortal([read_notice(f"n{n}") for n in range(17)])

    async def scenario(desk: Desk) -> None:
        ids = await listed(desk)
        portal.show_all_works = False
        await listed(desk)
        portal.show_all_works = True
        assert await listed(desk) == ids

    Desk(tmp_path, portal).run(scenario)


def test_two_like_notices_on_an_incomplete_list_stay_uncertain(tmp_path: Path) -> None:
    portal = FakePortal([read_notice("t", "one"), *(read_notice(f"n{n}") for n in range(20))])

    async def scenario(desk: Desk) -> None:
        one = (await listed(desk))[0]
        await desk.service.get_notices(NoticeQuery((one,)))
        portal.show_all_works = False
        portal.notices.insert(0, read_notice("t", "two"))
        await listed(desk)
        portal.show_all_works = True
        del portal.notices[1]
        left = (await listed(desk))[0]
        [notice] = (await desk.service.get_notices(NoticeQuery((left,)))).notices
        assert (notice.content.body_text, notice.change) == ("two", Change.FIRST_FETCH)
        assert notice.id != one

    Desk(tmp_path, portal).run(scenario)


def test_a_notice_that_was_fetched_from_an_incomplete_list_is_listed_only_once(
    tmp_path: Path,
) -> None:
    portal = FakePortal([read_notice(f"n{n}") for n in range(17)])

    async def scenario(desk: Desk) -> None:
        await listed(desk)
        portal.show_all_works = False
        first = (await listed(desk))[0]
        await desk.service.get_notices(NoticeQuery((first,)))
        portal.show_all_works = True
        first = (await listed(desk))[0]
        await desk.service.get_notices(NoticeQuery((first,)))
        ids = await listed(desk)
        assert len(ids) == 17
        times = len(opened(portal))
        result = await desk.service.get_notices(NoticeQuery((ids[0],)))
        assert result.notices[0].source is Source.ARCHIVE
        assert len(opened(portal)) == times

    Desk(tmp_path, portal).run(scenario)


def test_the_one_of_like_notices_that_is_left_is_not_mistaken(tmp_path: Path) -> None:
    portal = FakePortal([read_notice("t", "one"), read_notice("t", "two")])

    async def scenario(desk: Desk) -> None:
        first, _ = await listed(desk)
        assert texts(await desk.service.get_notices(NoticeQuery((first,)))) == ["one"]
        del portal.notices[0]
        left = (await listed(desk))[0]
        assert texts(await desk.service.get_notices(NoticeQuery((left,)))) == ["two"]

    Desk(tmp_path, portal).run(scenario)


@pytest.mark.parametrize("reason", ["full", "failed"])
@pytest.mark.parametrize("left_alone", [False, True])
def test_like_notices_with_a_file_that_cannot_be_compared_stay_apart(
    tmp_path: Path, reason: str, left_alone: bool
) -> None:
    first, second = (read_notice("t", "see file", {"x": data}) for data in (b"1", b"2"))
    portal, free = FakePortal([first, second]), [10**9]

    async def scenario(desk: Desk) -> None:
        one, two = await listed(desk)
        [known] = (await desk.service.get_notices(NoticeQuery((one,)))).notices
        if left_alone:
            del portal.notices[0]
            two = (await listed(desk))[0]
        if reason == "full":
            free[0] = 0
        else:

            def send_a_page_instead() -> None:
                for session in portal._sessions.values():  # pyright: ignore[reportPrivateUsage]
                    session.prepared = ""

            before_request(portal, "%3Aj_idt532=", send_a_page_instead)
        [other] = (await desk.service.get_notices(NoticeQuery((two,)))).notices
        assert other.id != known.id
        assert other.change is Change.FIRST_FETCH
        [file] = other.content.attachments
        if left_alone or reason == "failed":
            free[0] = 10**9
        assert file.id != known.content.attachments[0].id

    Desk(tmp_path, portal, free_space=lambda: free[0]).run(scenario)


@pytest.mark.parametrize("missing", ["funcForm%3Aopen%3A1", "bsd00702%3Ach%3Aj_idt514"])
def test_an_answer_without_the_notice_or_its_files_never_shows_those_of_another_one(
    tmp_path: Path, missing: str
) -> None:
    portal = FakePortal(
        [read_notice("t", "one", {"1": b"1"}), read_notice("t", "two", {"2": b"2"})]
    )

    async def scenario(desk: Desk) -> None:
        first, second = await listed(desk)

        def leave_out(request: httpx2.Request) -> None:
            if f"source={missing}".encode() in request.content and len(opened(portal)) == 2:
                portal.next_panels_missing = True

        portal.before_answer = leave_out
        result = await desk.service.get_notices(NoticeQuery((first, second)))
        assert texts(result) == ["one"]
        assert failures(result) == [(second, ErrorCode.PORTAL_UNAVAILABLE)]
        assert [record.latest_version for record in desk.archive.records()] == [1]

    Desk(tmp_path, portal).run(scenario)


def test_a_forced_fetch_says_which_files_it_could_not_compare(tmp_path: Path) -> None:
    notice = read_notice("a", "text", {"x": b"old", "y": b"2"})
    portal = FakePortal([notice])

    def break_first_file(request: httpx2.Request) -> None:
        if b"appendList%3A0%3Aj_idt532" in request.content:
            for session in portal._sessions.values():  # pyright: ignore[reportPrivateUsage]
                session.prepared = ""

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        known = (await desk.service.get_notices(NoticeQuery((a,)))).notices[0]
        notice.attachments["x"] = b"new"
        portal.before_answer = break_first_file
        result = await desk.service.get_notices(NoticeQuery((a,), force=True))
        assert result.notices[0].change is Change.UNCHANGED
        assert failures(result) == [(a, ErrorCode.ATTACHMENT_FAILED)]
        x, y = (file.id for file in known.content.attachments)
        assert x in result.failures[0].message
        assert y not in result.failures[0].message

        portal.before_answer = None
        result = await desk.service.get_notices(NoticeQuery((a,), force=True))
        assert (result.failures, result.notices[0].change) == ((), Change.UPDATED)

    Desk(tmp_path, portal).run(scenario)


def test_a_file_that_is_too_large_by_now_does_not_ask_to_be_repeated(tmp_path: Path) -> None:
    portal = FakePortal([read_notice("a", "text", {"x": b"123"})])

    async def fill(desk: Desk) -> None:
        await desk.service.get_notices(NoticeQuery(tuple(await listed(desk))))

    async def scenario(desk: Desk) -> None:
        result = await desk.service.get_notices(NoticeQuery(tuple(await listed(desk)), force=True))
        assert [failure.code for failure in result.failures] == [ErrorCode.ATTACHMENT_FAILED]
        assert "repeat" not in result.failures[0].message

    Desk(tmp_path, portal).run(fill)
    Desk(tmp_path, portal, limits=Limits(file_bytes=2)).run(scenario)


def test_an_identifier_that_ends_during_the_call_fails_alone(tmp_path: Path) -> None:
    portal = FakePortal([read_notice("t", "one")])

    async def scenario(desk: Desk) -> None:
        [old] = await listed(desk)
        portal.notices.append(read_notice("t", "two"))
        _, other = await listed(desk)
        await desk.service.get_notices(NoticeQuery((other,)))
        del portal.notices[1]
        [new] = [each for each in await listed(desk) if each.startswith("p-")]
        result = await desk.service.get_notices(NoticeQuery((new, old)))
        assert texts(result) == ["one"]
        assert failures(result) == [(old, ErrorCode.IDENTITY_UNCONFIRMED)]

    Desk(tmp_path, portal).run(scenario)


def test_nothing_is_sent_any_more_after_the_new_session_has_failed(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a")])

    def end_all_sessions() -> None:
        portal.expire_session()
        portal.sessions_never_work = True

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        on_open(portal, 0, end_all_sessions)
        result = await desk.service.get_notices(NoticeQuery((a,)))
        assert (a, ErrorCode.PORTAL_SESSION_FAILED) in failures(result)
        assert portal.login_attempts == 2  # the first one, and one new one

    Desk(tmp_path, portal).run(scenario)
