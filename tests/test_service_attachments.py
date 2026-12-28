"""Attachments, and everything else while nothing can be archived."""

from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fake_portal import FakeNotice, FakePortal
from support import (
    Desk,
    FakeClock,
    before_request,
    listed,
    opened,
    slow_down,
    texts,
)

from notices_mcp.archive import Archive, ArchiveError, Limits
from notices_mcp.models import AlertCode, AttachmentStatus, Change, ErrorCode, StoredAttachment
from notices_mcp.service import (
    AttachmentQuery,
    AttachmentResult,
    ListQuery,
    NoticeQuery,
    PortalStatus,
    Source,
)

FULL = Limits(archive_bytes=1)
RECEIVING = "%3Aj_idt532="


async def files_of(desk: Desk, notice_id: str, *, force: bool = False) -> list[StoredAttachment]:
    result = await desk.service.get_notices(NoticeQuery((notice_id,), force=force))
    return list(result.notices[0].content.attachments)


async def get(desk: Desk, attachment_id: str) -> AttachmentResult:
    result = await desk.service.get_attachment(AttachmentQuery(attachment_id))
    assert desk.archive.journal() == []
    return result


def data(result: AttachmentResult) -> bytes:
    assert result.failures == ()
    assert result.attachment
    handle = result.attachment.content
    return handle.read(0, handle.size)


def codes(result: AttachmentResult) -> list[tuple[str, ErrorCode]]:
    assert result.attachment is None
    return [(failure.id, failure.code) for failure in result.failures]


def lose_prepared_files(portal: FakePortal) -> Callable[[], None]:
    """Let the portal send a page instead of the next file."""

    def lose() -> None:
        for session in portal._sessions.values():  # pyright: ignore[reportPrivateUsage]
            session.prepared = ""

    return lose


def test_an_archived_file_needs_no_portal(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", attachments={"表.pdf": b"%PDF-1"})])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        [file] = await files_of(desk, a)
        portal.notices.clear()
        sent = len(portal.requests)
        result = await get(desk, file.id)
        assert data(result) == b"%PDF-1"
        assert result.attachment
        assert (result.attachment.id, result.attachment.file_name) == (file.id, "表.pdf")
        assert result.attachment.media_type == "application/pdf"
        assert result.attachment.source is Source.ARCHIVE
        assert result.portal.status is PortalStatus.NOT_ACCESSED
        assert len(portal.requests) == sent

    Desk(tmp_path, portal).run(scenario)


def test_a_file_tells_when_the_portal_showed_the_same_for_the_last_time(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", attachments={"x": b"1", "y": b"2"})])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        x, y = await files_of(desk, a)

        async def seen() -> tuple[Source, datetime]:
            file = (await get(desk, x.id)).attachment
            assert file
            return file.source, file.confirmed_at

        source, first = await seen()
        assert source is Source.ARCHIVE
        desk.clock.elapsed += 3600
        assert await seen() == (source, first)

        # The notice is the same, but one of its files does not arrive.
        before_request(portal, RECEIVING, lose_prepared_files(portal))
        [failure] = (await desk.service.get_notices(NoticeQuery((a,), force=True))).failures
        assert x.id in failure.message
        assert await seen() == (source, first)

        await desk.service.get_notices(NoticeQuery((a,), force=True))
        assert await seen() > (source, first + timedelta(hours=1))
        assert (await get(desk, y.id)).attachment

    Desk(tmp_path, portal).run(scenario)


def test_a_file_that_arrives_later_does_not_confirm_the_others(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", attachments={"x": b"1", "y": b"2"})])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        before_request(portal, RECEIVING, lose_prepared_files(portal))
        x, y = await files_of(desk, a)
        before = (await get(desk, y.id)).attachment
        desk.clock.elapsed += 3600
        late = (await get(desk, x.id)).attachment
        assert before and late
        assert late.source is Source.PORTAL
        assert late.confirmed_at > before.confirmed_at + timedelta(hours=1)
        after = (await get(desk, y.id)).attachment
        assert after and after.confirmed_at == before.confirmed_at

    Desk(tmp_path, portal).run(scenario)


def test_a_temporary_copy_comes_from_the_portal(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", attachments={"x": b"1"})])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        [x] = await files_of(desk, a)
        first = (await get(desk, x.id)).attachment
        desk.clock.elapsed += 60
        sent = len(portal.requests)
        again = (await get(desk, x.id)).attachment
        assert len(portal.requests) == sent
        assert first and again
        assert first.source is again.source is Source.PORTAL
        assert again.confirmed_at == first.confirmed_at

    Desk(tmp_path, portal, limits=FULL).run(scenario)


# --- Full archive --------------------------------------------------------------------------


def test_everything_but_archiving_works_with_a_full_archive(tmp_path: Path) -> None:
    notice = FakeNotice("a", "one", attachments={"x.txt": b"1", "y": b"22"})
    portal = FakePortal([notice, FakeNotice("b", "read", unread=False)])

    async def scenario(desk: Desk) -> None:
        a, b = await listed(desk)
        result = await desk.service.get_notices(NoticeQuery((a, b)))
        assert (result.failures, texts(result)) == ((), ["one", "read"])
        assert [each.version for each in result.notices] == [None, None]
        x, y = result.notices[0].content.attachments
        assert (x.status, x.size, x.displayed_size) == (AttachmentStatus.CAPACITY, None, "1B")
        assert x.media_type == "text/plain"
        assert not any("j_idt532" in field for sent in portal.requests for field in sent.fields)

        # A file comes from the portal and leaves the notice unread.
        fetched = await get(desk, y.id)
        assert data(fetched) == b"22"
        assert fetched.attachment
        assert fetched.attachment.source is Source.PORTAL
        assert fetched.portal.status is PortalStatus.CURRENT
        assert notice.unread
        # Its parts are served from the temporary copy.
        sent = len(portal.requests)
        assert data(await get(desk, y.id)) == b"22"
        assert len(portal.requests) == sent

        # The notice keeps the identifiers of its files as long as it is the same.
        assert [file.id for file in await files_of(desk, a)] == [x.id, y.id]
        forced = await files_of(desk, a, force=True)
        assert [file.size for file in forced] == [1, 2]
        sent = len(portal.requests)
        assert data(await get(desk, forced[0].id)) == b"1"
        assert len(portal.requests) == sent

        assert [alert.code for alert in desk.service.alerts()] == [AlertCode.ARCHIVE_CAPACITY]
        assert (await desk.service.list_notices(ListQuery())).total == 2
        assert notice.unread

    Desk(tmp_path, portal, limits=FULL).run(scenario)
    assert not any((tmp_path / "blobs").iterdir())


def test_updates_are_detected_while_archiving_is_stopped(tmp_path: Path) -> None:
    notice = FakeNotice("a", "one", attachments={"x": b"1", "y": b"2"})
    portal, clock = FakePortal([notice]), FakeClock()

    async def fill(desk: Desk) -> None:
        [a] = await listed(desk)
        await files_of(desk, a)

    Desk(tmp_path, portal, clock=clock).run(fill)

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)

        async def forced() -> tuple[Change | None, int | None]:
            result = await desk.service.get_notices(NoticeQuery((a,), force=True))
            return result.notices[0].change, result.notices[0].version

        known = await files_of(desk, a)
        assert await forced() == (Change.UNCHANGED, 1)
        assert await files_of(desk, a) == known
        notice.attachments["y"] = b"3"
        assert await forced() == (Change.UPDATED, None)
        assert data(await get(desk, known[1].id)) == b"2"  # what is archived stays

    Desk(tmp_path, portal, clock=clock, limits=FULL).run(scenario)


def test_a_skipped_file_is_archived_once_that_is_possible(tmp_path: Path) -> None:
    portal, free = FakePortal([FakeNotice("a", attachments={"x": b"1", "y": b"2"})]), [10**9]

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        before_request(portal, RECEIVING, lambda: free.append(50_000_000))
        x, y = await files_of(desk, a)
        assert x.status is y.status is AttachmentStatus.CAPACITY
        assert [alert.code for alert in desk.service.alerts()] == [AlertCode.ARCHIVE_CAPACITY]
        free.append(10**9)
        assert desk.service.alerts() == []
        assert data(await get(desk, x.id)) == b"1"
        portal.notices.clear()
        await listed(desk)
        # Now the text and this file are archived, and the other one is lost.
        [kept] = (await desk.service.get_notices(NoticeQuery((a,)))).notices
        assert kept.source is Source.ARCHIVE
        assert [(file.id, file.status) for file in kept.content.attachments] == [
            (x.id, AttachmentStatus.ARCHIVED),
            (y.id, AttachmentStatus.CAPACITY),
        ]
        assert codes(await get(desk, y.id)) == [(y.id, ErrorCode.NO_LONGER_POSTED)]
        assert data(await get(desk, x.id)) == b"1"

    Desk(tmp_path, portal, free_space=lambda: free[-1]).run(scenario)


def test_a_failed_file_is_archived_when_it_is_asked_for(tmp_path: Path) -> None:
    portal, clock = FakePortal([FakeNotice("a", attachments={"x": b"1", "y": b"2"})]), FakeClock()
    ids: list[str] = []

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)

        before_request(portal, RECEIVING, lose_prepared_files(portal))
        x, y = await files_of(desk, a)
        assert (x.status, y.status) == (AttachmentStatus.FAILED, AttachmentStatus.ARCHIVED)
        assert data(await get(desk, x.id)) == b"1"
        x, _ = await files_of(desk, a)
        assert (x.status, x.size) == (AttachmentStatus.ARCHIVED, 1)
        ids.append(x.id)

    async def later(desk: Desk) -> None:
        assert data(await get(desk, ids[0])) == b"1"

    Desk(tmp_path, portal, clock=clock).run(scenario)
    portal.maintenance = True
    Desk(tmp_path, portal, clock=clock).run(later)


def test_a_file_over_the_limit_is_relayed_but_not_archived(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", attachments={"x": b"12345", "y": b"1234567890"})])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        x, y = await files_of(desk, a)
        assert x.status is y.status is AttachmentStatus.TOO_LARGE
        assert data(await get(desk, x.id)) == b"12345"
        assert codes(await get(desk, y.id)) == [(y.id, ErrorCode.ATTACHMENT_TOO_LARGE_TO_RELAY)]
        assert (await files_of(desk, a))[0].status is AttachmentStatus.TOO_LARGE
        assert desk.service.alerts() == []
        assert portal.notices[0].unread

    Desk(tmp_path, portal, limits=Limits(file_bytes=4, spool_bytes=8)).run(scenario)


# --- Which file it is ----------------------------------------------------------------------


def test_the_file_of_the_right_one_of_like_notices_is_fetched(tmp_path: Path) -> None:
    portal = FakePortal(
        [
            FakeNotice("twin", "same", attachments={"other": b"0"}),
            FakeNotice("twin", "one", unread=False, attachments={"x": b"1"}),
            FakeNotice("twin", "two", attachments={"x": b"2"}),
        ]
    )

    async def scenario(desk: Desk) -> None:
        _, one, two = await listed(desk)
        [first] = await files_of(desk, one)
        [second] = await files_of(desk, two)
        assert data(await get(desk, second.id)) == b"2"
        assert data(await get(desk, first.id)) == b"1"
        assert [notice.unread for notice in portal.notices] == [True, False, True]

    Desk(tmp_path, portal, limits=FULL).run(scenario)


def test_like_files_of_a_notice_are_told_apart_by_their_order(tmp_path: Path) -> None:
    # The space is not part of the name on the page.
    portal = FakePortal([FakeNotice("a", attachments={"x": b"1", "x ": b"2"})])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        first, second = await files_of(desk, a)
        assert data(await get(desk, second.id)) == b"2"
        assert data(await get(desk, first.id)) == b"1"

    Desk(tmp_path, portal, limits=FULL).run(scenario)


@pytest.mark.parametrize("changed", ["text", "file"])
def test_a_file_of_a_notice_that_has_changed_is_not_mixed_up(tmp_path: Path, changed: str) -> None:
    notice = FakeNotice("a", "one", attachments={"x": b"1"})
    portal = FakePortal([notice])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        [file] = await files_of(desk, a)
        if changed == "text":
            notice.body = "two"
        else:
            notice.attachments = {"y": b"1"}
        result = await get(desk, file.id)
        assert codes(result) == [(file.id, ErrorCode.ATTACHMENT_FAILED)]
        assert "force" in result.failures[0].message
        assert notice.unread

    Desk(tmp_path, portal, limits=FULL).run(scenario)


# --- Failures ------------------------------------------------------------------------------


def test_a_missing_file_gives_a_reason(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", attachments={"x": b"1"}), FakeNotice("b")])

    async def scenario(desk: Desk) -> None:
        unknown = await get(desk, "a-000000000000")
        assert codes(unknown) == [("a-000000000000", ErrorCode.UNKNOWN_ID)]
        assert "get_notices" in unknown.failures[0].message
        assert portal.requests == []

        a = (await listed(desk))[0]
        [file] = await files_of(desk, a)
        portal.maintenance = True
        closed = await get(desk, file.id)
        assert codes(closed) == [(file.id, ErrorCode.PORTAL_UNAVAILABLE)]
        assert closed.portal.status is PortalStatus.STALE

        portal.maintenance = False
        portal.notices.pop(0)
        gone = await get(desk, file.id)
        assert codes(gone) == [(file.id, ErrorCode.NO_LONGER_POSTED)]
        assert gone.portal.status is PortalStatus.CURRENT

    Desk(tmp_path, portal, limits=FULL).run(scenario)


@pytest.mark.parametrize("limits", [None, FULL])
def test_a_file_that_takes_longer_than_a_call_is_refused(
    tmp_path: Path, limits: Limits | None
) -> None:
    portal = FakePortal([FakeNotice("a", attachments={"x": b"1"})])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        slow_down(desk, lambda content: 500 if RECEIVING.encode() in content else 0.2)
        [file] = await files_of(desk, a)
        started = desk.clock.elapsed
        result = await get(desk, file.id)
        assert desk.clock.elapsed - started <= 60
        assert codes(result) == [(file.id, ErrorCode.ATTACHMENT_FAILED)]
        assert "longer than one call" in result.failures[0].message
        assert portal.notices[0].unread

    Desk(tmp_path, portal, limits=limits).run(scenario)


def test_an_expired_session_does_not_prevent_a_download(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", attachments={"x": b"1"})])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        [file] = await files_of(desk, a)
        before_request(portal, RECEIVING, portal.expire_session)
        assert data(await get(desk, file.id)) == b"1"
        assert portal.notices[0].unread
        assert len(opened(portal)) == 3

    Desk(tmp_path, portal, limits=FULL).run(scenario)


def test_a_notice_that_stays_read_is_reported_with_the_file(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", attachments={"x": b"1"})])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        [file] = await files_of(desk, a)
        portal.unread_toggle_works = False
        result = await desk.service.get_attachment(AttachmentQuery(file.id))
        assert result.attachment
        assert [(each.id, each.code) for each in result.failures] == [
            (a, ErrorCode.UNREAD_NOT_RESTORED)
        ]

    Desk(tmp_path, portal, limits=FULL).run(scenario)


# --- Alerts --------------------------------------------------------------------------------


def test_alerts_tell_what_the_administrator_has_to_do(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a")])
    portal.survey_reminders = 1

    async def scenario(desk: Desk) -> None:
        assert desk.service.alerts() == []
        [a] = await listed(desk)
        [survey] = desk.service.alerts()
        assert survey.code is AlertCode.SURVEY_REMINDER
        assert "Student" in survey.message

        (tmp_path / "cache").rmdir()
        desk.archive._db.execute("PRAGMA query_only = ON")  # pyright: ignore[reportPrivateUsage]
        await files_of(desk, a)
        portal.password = "another"
        portal.expire_session()
        await listed(desk)
        alerts = {alert.code: alert for alert in desk.service.alerts()}
        assert alerts.keys() == {
            AlertCode.SURVEY_REMINDER,
            AlertCode.LOGIN_STOPPED,
            AlertCode.ARCHIVE_WRITE_FAILED,
        }
        action = alerts[AlertCode.LOGIN_STOPPED].administrator_action
        for part in ("PORTAL_PASSWORD", "docker compose up -d", "clear-login-stop"):
            assert part in action
        assert all(alert.message and alert.administrator_action for alert in alerts.values())

    Desk(tmp_path, portal).run(scenario)


def test_the_capacity_alert_names_usage_and_limit(tmp_path: Path) -> None:
    async def full(desk: Desk) -> None:
        [alert] = desk.service.alerts()
        assert "of 12 MB" in alert.message
        assert "ARCHIVE_LIMIT_MB" in alert.administrator_action

    async def no_space(desk: Desk) -> None:
        [alert] = desk.service.alerts()
        assert alert.code is AlertCode.ARCHIVE_CAPACITY
        assert "disk" in alert.administrator_action

    (tmp_path / "blobs" / "00").mkdir(parents=True)
    (tmp_path / "blobs" / "00" / "00").write_bytes(bytes(12_000_000))
    limits = Limits(archive_bytes=12_000_000)
    Desk(tmp_path, FakePortal(), limits=limits).run(full)
    Desk(tmp_path, FakePortal(), free_space=lambda: 0).run(no_space)


@pytest.mark.parametrize("catalog_works", [True, False])
def test_a_file_that_cannot_be_archived_is_relayed(tmp_path: Path, catalog_works: bool) -> None:
    portal = FakePortal([FakeNotice("a", attachments={"x": b"1"})])

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)

        async def fail(_: object) -> None:
            raise OSError

        desk.archive.store_blob = fail  # pyright: ignore[reportAttributeAccessIssue]
        if not catalog_works:
            desk.archive._db.execute("PRAGMA query_only = ON")  # pyright: ignore[reportPrivateUsage]
        [file] = await files_of(desk, a)
        assert file.status is AttachmentStatus.FAILED
        assert data(await get(desk, file.id)) == b"1"
        assert [alert.code for alert in desk.service.alerts()] == [AlertCode.ARCHIVE_WRITE_FAILED]

    Desk(tmp_path, portal).run(scenario)


def test_a_failed_write_is_still_known_after_the_restoration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    portal = FakePortal([FakeNotice("a", "text")])

    def fail(*_: object) -> None:
        raise ArchiveError

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)
        with monkeypatch.context() as patch:
            patch.setattr(Archive, "save_version", fail)
            result = await desk.service.get_notices(NoticeQuery((a,)))
        assert texts(result) == ["text"]
        assert [alert.code for alert in desk.service.alerts()] == [AlertCode.ARCHIVE_WRITE_FAILED]
        await listed(desk)
        assert desk.service.alerts() == []

    Desk(tmp_path, portal).run(scenario)


def test_a_file_of_an_earlier_version_does_not_replace_a_newer_one(tmp_path: Path) -> None:
    notice = FakeNotice("a", "one", attachments={"x": b"1"})
    portal, free = FakePortal([notice]), [10**9]

    async def scenario(desk: Desk) -> None:
        [a] = await listed(desk)

        before_request(portal, RECEIVING, lose_prepared_files(portal))
        [old] = await files_of(desk, a)
        notice.body = "two"
        await files_of(desk, a, force=True)
        notice.body = "one"  # as in the first version again
        assert data(await get(desk, old.id)) == b"1"
        [latest] = (await desk.service.get_notices(NoticeQuery((a,)))).notices
        assert (latest.version, latest.content.body_text) == (2, "two")
        assert desk.service.alerts() == []

    Desk(tmp_path, portal, free_space=lambda: free[0]).run(scenario)
