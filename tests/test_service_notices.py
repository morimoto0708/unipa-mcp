from datetime import datetime
from pathlib import Path

import pytest
from fake_portal import FakeNotice, FakePortal
from support import Desk

from notices_mcp.archive import VersionDraft, new_attachment_id
from notices_mcp.models import (
    AttachmentStatus,
    ErrorCode,
    InvalidArguments,
    ListEntry,
    Period,
    PostingStatus,
    StoredAttachment,
    Unseen,
    VersionContent,
)
from notices_mcp.service import (
    ListQuery,
    NoticeQuery,
    NoticeResult,
    PortalStatus,
    Source,
)


def content(title: str, body: str, *files: StoredAttachment) -> VersionContent:
    return VersionContent(title, body, "sender", "category", Period("from", "to"), files)


def file(name: str, status: AttachmentStatus = AttachmentStatus.ARCHIVED) -> StoredAttachment:
    sha256 = "0" * 64 if status is AttachmentStatus.ARCHIVED else None
    return StoredAttachment(new_attachment_id(), name, "text/plain", 5, "5B", sha256, status)


def archived(desk: Desk, *versions: VersionContent) -> tuple[str, list[datetime]]:
    """Put a notice into the archive as if it had been fetched; gives its id and the times."""
    entry = ListEntry(versions[0].title, "", False, False, None, None, {}, {})
    at = desk.clock.now()
    [record] = desk.archive.apply_list([Unseen(entry)], complete=False, at=at)
    assert record
    times: list[datetime] = []
    for version in versions:
        desk.clock.elapsed += 60
        times.append(desk.clock.now())
        desk.archive.save_version(record.id, VersionDraft(version, "", True, times[-1]))
    return record.id, times


def failures(result: NoticeResult) -> list[tuple[str, ErrorCode]]:
    return [(failure.id, failure.code) for failure in result.failures]


# --- From the archive ----------------------------------------------------------------------


def test_archived_notices_are_returned_with_versions_and_attachments(tmp_path: Path) -> None:
    portal = FakePortal()

    async def scenario(desk: Desk) -> None:
        old = content("a", "one")
        new = content("a", "two", file("1.txt"), file("2.txt", AttachmentStatus.TOO_LARGE))
        a, times = archived(desk, old, new)
        b, _ = archived(desk, content("b", "three"))
        result = await desk.service.get_notices(NoticeQuery((b, a)))
        assert result.failures == ()
        assert result.portal.status is PortalStatus.NOT_ACCESSED
        assert result.portal.reason is None
        [first, second] = result.notices
        assert (first.id, first.requested_id, first.content.body_text) == (b, b, "three")
        assert (second.id, second.content) == (a, new)
        assert (second.version, second.versions) == (2, ((1, times[0]), (2, times[1])))
        assert (second.fetched_at, second.confirmed_at) == (times[1], times[1])
        assert (second.source, second.change) == (Source.ARCHIVE, None)
        assert second.posting_status is PostingStatus.POSTED

        earlier = await desk.service.get_notices(NoticeQuery((a,), version=1))
        assert earlier.failures == ()
        assert (earlier.notices[0].content, earlier.notices[0].version) == (old, 1)
        assert earlier.notices[0].versions == second.versions

    Desk(tmp_path, portal).run(scenario)
    assert portal.requests == []


def test_the_archive_answers_while_the_portal_is_closed(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a")])
    portal.maintenance = True

    async def scenario(desk: Desk) -> None:
        a, _ = archived(desk, content("a", "one"))
        await desk.service.list_notices(ListQuery())
        sent, waited = len(portal.requests), desk.clock.elapsed
        result = await desk.service.get_notices(NoticeQuery((a,)))
        assert [notice.content.body_text for notice in result.notices] == ["one"]
        assert (len(portal.requests), desk.clock.elapsed) == (sent, waited)

    Desk(tmp_path, portal).run(scenario)


def test_invalid_identifiers_are_named_and_the_others_returned(tmp_path: Path) -> None:
    portal = FakePortal()

    async def scenario(desk: Desk) -> None:
        a, _ = archived(desk, content("a", "one"))
        result = await desk.service.get_notices(NoticeQuery(("n-000000000000", a, "p-1", "", a)))
        assert [notice.id for notice in result.notices] == [a]
        unknown = ErrorCode.UNKNOWN_ID
        assert failures(result) == [("n-000000000000", unknown), ("p-1", unknown), ("", unknown)]
        assert all("list_notices" in failure.message for failure in result.failures)
        assert result.portal.status is PortalStatus.NOT_ACCESSED

        for number in (2, 0, -1, 10**30):
            missing = await desk.service.get_notices(NoticeQuery((a,), version=number))
            assert failures(missing) == [(a, ErrorCode.INVALID_ARGUMENTS)]
            assert "version" in missing.failures[0].message
        unknown_version = await desk.service.get_notices(NoticeQuery(("x",), version=1))
        assert failures(unknown_version) == [("x", unknown)]

    Desk(tmp_path, portal).run(scenario)
    assert portal.requests == []


@pytest.mark.parametrize(
    ("query", "named"),
    [
        (NoticeQuery(()), "ids"),
        (NoticeQuery(tuple(f"n-{n}" for n in range(11))), "ids"),
        (NoticeQuery(("n-1", "n-2"), version=1), "version"),
        (NoticeQuery(("n-1",), force=True, version=1), "force"),
    ],
)
def test_senseless_arguments_never_reach_the_portal(
    tmp_path: Path, query: NoticeQuery, named: str
) -> None:
    portal = FakePortal()

    async def scenario(desk: Desk) -> None:
        with pytest.raises(InvalidArguments, match=named):
            await desk.service.get_notices(query)

    Desk(tmp_path, portal).run(scenario)
    assert portal.requests == []


def test_a_provisional_notice_has_no_earlier_versions(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("twin"), FakeNotice("twin")])

    async def scenario(desk: Desk) -> None:
        twin = (await desk.service.list_notices(ListQuery())).notices[0].id
        sent = len(portal.requests)
        result = await desk.service.get_notices(NoticeQuery((twin,), version=1))
        assert failures(result) == [(twin, ErrorCode.INVALID_ARGUMENTS)]
        assert len(portal.requests) == sent

    Desk(tmp_path, portal).run(scenario)
