import sqlite3
import stat
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest
from support import FakeClock

from notices_mcp.archive import LAST_COMPLETE_LIST, Archive, ArchiveError
from notices_mcp.matching import list_key, match
from notices_mcp.models import Ambiguous, CatalogRecord, Certain, ListEntry, PostingStatus


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def archive(tmp_path: Path, clock: FakeClock) -> Iterator[Archive]:
    with Archive(tmp_path, clock) as opened:
        yield opened


def entry(title: str = "休講", *, unread: bool = True, attention: bool = False) -> ListEntry:
    return ListEntry(
        title=title,
        category="授業",
        unread=unread,
        attention=attention,
        posted_on=date(2026, 4, 1),
        portal_id=None,
        open_fields={},
        unread_fields={},
    )


def check(
    archive: Archive, clock: FakeClock, *entries: ListEntry, complete: bool = True
) -> list[CatalogRecord | None]:
    clock.elapsed += 60
    return archive.apply_list(match(entries, archive.records()), complete=complete, at=clock.now())


def statuses(archive: Archive) -> dict[str, PostingStatus]:
    return {record.title: record.posting_status for record in archive.records()}


# --- Catalog -------------------------------------------------------------------------------


def test_a_notice_keeps_its_identifier_and_takes_over_what_the_list_shows(
    archive: Archive, clock: FakeClock
) -> None:
    [first] = check(archive, clock, entry())
    [again] = check(archive, clock, entry(unread=False, attention=True))
    assert first and again
    assert first.id == again.id
    assert first.id.startswith("n-")
    assert len(first.id) == 14
    assert (first.unread, first.attention) == (True, False)
    assert (again.unread, again.attention) == (False, True)
    assert again.first_seen_at == first.first_seen_at
    assert again.last_seen_at == clock.now()
    assert (again.latest_version, again.content_fetched_at) == (None, None)
    assert archive.records() == [again]


def test_only_a_complete_list_marks_notices_as_removed(archive: Archive, clock: FakeClock) -> None:
    check(archive, clock, entry("a"), entry("b"))
    checked = archive.get(LAST_COMPLETE_LIST)
    assert checked == clock.now().isoformat(timespec="microseconds")
    check(archive, clock, entry("a"), entry("c"), complete=False)
    assert set(statuses(archive).values()) == {PostingStatus.POSTED}
    assert archive.get(LAST_COMPLETE_LIST) == checked
    check(archive, clock, entry("a"))
    assert statuses(archive) == {
        "a": PostingStatus.POSTED,
        "b": PostingStatus.REMOVED,
        "c": PostingStatus.REMOVED,
    }


def test_an_ambiguous_entry_gets_no_record_and_makes_its_candidates_unconfirmed(
    archive: Archive, clock: FakeClock
) -> None:
    check(archive, clock, entry("a"), entry("b"))
    assert check(archive, clock, entry("a"), entry("a"), entry("b"))[:2] == [None, None]
    assert statuses(archive) == {"a": PostingStatus.UNCONFIRMED, "b": PostingStatus.POSTED}
    check(archive, clock, entry("b"))
    assert statuses(archive)["a"] is PostingStatus.REMOVED


def test_a_reappearing_notice_is_certain_again_after_it_was_settled(
    archive: Archive, clock: FakeClock
) -> None:
    [first] = check(archive, clock, entry())
    check(archive, clock)
    assert check(archive, clock, entry()) == [None]
    assert first
    settled = archive.settle(entry(unread=False), first.id, alone=True, at=clock.now())
    assert (settled.id, settled.posting_status) == (first.id, PostingStatus.POSTED)
    assert settled.unread is False
    [again] = check(archive, clock, entry())
    assert again
    assert again.id == first.id


def test_the_last_of_several_like_notices_is_never_taken_for_another_one(
    archive: Archive, clock: FakeClock
) -> None:
    check(archive, clock, entry(), entry())
    known = archive.settle(entry(), None, alone=False, at=clock.now())
    # Now one of the two leaves the portal, and nothing tells which one.
    assert match([entry()], archive.records()) == [Ambiguous(entry(), (known,))]
    settled = archive.settle(entry(), None, alone=True, at=clock.now())
    assert settled.id != known.id
    assert [type(found) for found in match([entry()], archive.records())] == [Ambiguous]


def test_an_unknown_identifier_cannot_be_settled(archive: Archive, clock: FakeClock) -> None:
    with pytest.raises(KeyError):
        archive.settle(entry(), "n-unknown", alone=True, at=clock.now())


# --- Shared state and journal --------------------------------------------------------------


def test_state_requests_and_journal_survive_reopening(tmp_path: Path, clock: FakeClock) -> None:
    with Archive(tmp_path, clock) as archive:
        [known] = check(archive, clock, entry())
        assert known
        archive.set("login_stop", "1")
        archive.set("other", "2")
        archive.set("other", None)
        archive.log_request(clock.now())
        archive.journal_add(known.id, known.list_key)
        archive.journal_add("p-provisional", list_key(entry("b")))
        opened_at = clock.now()
    clock.elapsed += 30
    with Archive(tmp_path, clock) as archive:
        assert archive.records() == [known]
        assert (archive.get("login_stop"), archive.get("other")) == ("1", None)
        assert archive.requests_since(opened_at - timedelta(seconds=1)) == [opened_at]
        assert archive.requests_since(opened_at) == []
        assert [(e.notice_id, e.list_key) for e in archive.journal()] == [
            (known.id, known.list_key),
            ("p-provisional", list_key(entry("b"))),
        ]
        archive.journal_add(known.id, known.list_key)  # opened again before it was confirmed
        assert archive.journal()[0].opened_at == opened_at
        archive.journal_remove(known.id)
        assert [e.notice_id for e in archive.journal()] == ["p-provisional"]


def test_requests_older_than_an_hour_are_forgotten(archive: Archive, clock: FakeClock) -> None:
    start = clock.now()
    archive.log_request(start)
    clock.elapsed += 3600.5
    archive.log_request(clock.now())
    assert archive.requests_since(start - timedelta(days=1)) == [clock.now()]


# --- Files ---------------------------------------------------------------------------------


def test_only_the_owner_can_read_the_archive(tmp_path: Path, clock: FakeClock) -> None:
    directory = tmp_path / "data"
    directory.mkdir(mode=0o755)
    (directory / "staging").mkdir()
    (directory / "staging" / "left over").write_text("x")
    with Archive(directory, clock) as archive:
        check(archive, clock, entry())
        paths = [directory, *directory.rglob("*")]
        assert {path.name for path in paths} == {"data", "archive.db", "blobs", "staging"}
        for path in paths:
            mode = stat.S_IMODE(path.stat().st_mode)
            assert mode == (0o700 if path.is_dir() else 0o600)


def test_a_newer_schema_is_refused_and_left_alone(tmp_path: Path, clock: FakeClock) -> None:
    Archive(tmp_path, clock).close()
    path = tmp_path / "archive.db"
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA user_version = 99")
    connection.close()
    before = path.read_bytes()
    with pytest.raises(ArchiveError, match="newer"):
        Archive(tmp_path, clock)
    assert path.read_bytes() == before


def test_a_failed_write_changes_nothing_and_quotes_nothing(
    archive: Archive, clock: FakeClock, tmp_path: Path
) -> None:
    check(archive, clock, entry("marker"))
    before = archive.records()
    other = sqlite3.connect(tmp_path / "archive.db")
    other.execute(
        "CREATE TRIGGER refuse BEFORE INSERT ON notices WHEN NEW.title = 'marker-bad' "
        "BEGIN SELECT RAISE(ABORT, 'marker-reason'); END"
    )
    other.close()
    with pytest.raises(ArchiveError) as caught:
        check(archive, clock, replace(entry("marker"), unread=False), entry("marker-bad"))
    assert "marker" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert archive.records() == before
    [known] = match([entry("marker")], archive.records())
    assert isinstance(known, Certain)
