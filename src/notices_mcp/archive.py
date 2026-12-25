"""The only owner of the storage: catalog, versions, files, and state that survives a restart."""

import secrets
import shutil
import sqlite3
from collections.abc import Generator, Sequence
from contextlib import contextmanager, suppress
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Self

from notices_mcp.matching import list_key
from notices_mcp.models import (
    JST,
    Ambiguous,
    CatalogRecord,
    Certain,
    Clock,
    JournalEntry,
    ListEntry,
    Match,
    PostingStatus,
    Unseen,
)

LAST_COMPLETE_LIST = "last_complete_list_at"

_HOUR = timedelta(hours=1)
_SCHEMA_VERSION = 1
_SCHEMA = """
CREATE TABLE notices (
    id TEXT PRIMARY KEY,
    list_key TEXT NOT NULL,
    title TEXT NOT NULL,
    posted_on TEXT,
    attention INTEGER NOT NULL,
    unread INTEGER,
    posting_status TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
) STRICT;
CREATE INDEX notices_by_list_key ON notices (list_key);
CREATE TABLE versions (
    notice_id TEXT NOT NULL REFERENCES notices (id),
    number INTEGER NOT NULL,
    complete INTEGER NOT NULL,
    text_hash TEXT NOT NULL,
    title TEXT NOT NULL,
    body_text TEXT NOT NULL,
    body_html TEXT NOT NULL,
    sender TEXT NOT NULL,
    category TEXT NOT NULL,
    period_start TEXT,
    period_end TEXT,
    fetched_at TEXT NOT NULL,
    confirmed_at TEXT NOT NULL,
    PRIMARY KEY (notice_id, number)
) STRICT;
CREATE TABLE attachments (
    id TEXT PRIMARY KEY,
    notice_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    position INTEGER NOT NULL,
    file_name TEXT NOT NULL,
    media_type TEXT NOT NULL,
    size INTEGER,
    displayed_size TEXT,
    sha256 TEXT,
    status TEXT NOT NULL,
    FOREIGN KEY (notice_id, version) REFERENCES versions (notice_id, number) ON DELETE CASCADE
) STRICT;
CREATE INDEX attachments_by_version ON attachments (notice_id, version);
-- No reference to notices: a notice may be opened before it is known which one it is.
CREATE TABLE restore_journal (
    notice_id TEXT PRIMARY KEY,
    list_key TEXT NOT NULL,
    opened_at TEXT NOT NULL
) STRICT;
CREATE TABLE portal_requests (sent_at TEXT NOT NULL) STRICT;
CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT;
"""
_RECORDS = """
SELECT notices.*, latest.number, latest.fetched_at
FROM notices LEFT JOIN versions AS latest ON latest.notice_id = notices.id AND latest.number =
    (SELECT max(number) FROM versions WHERE notice_id = notices.id AND complete)
"""


class ArchiveError(Exception):
    """The storage cannot be used, or a write failed and changed nothing. Quotes no content."""


class Archive:
    """Implements StateStore. One process opens it at a time."""

    def __init__(self, directory: Path, clock: Clock) -> None:
        self._clock = clock
        self._blobs = directory / "blobs"
        self._staging = directory / "staging"
        with suppress(PermissionError):  # a mounted directory may belong to somebody else
            directory.chmod(0o700)
        database = directory / "archive.db"
        database.touch(mode=0o600)
        self._db = sqlite3.connect(database, autocommit=True)
        try:
            self._prepare_schema()
        except BaseException:
            self._db.close()
            raise
        shutil.rmtree(self._staging, ignore_errors=True)
        for path in (self._blobs, self._staging):
            path.mkdir(mode=0o700, exist_ok=True)

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _prepare_schema(self) -> None:
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        [version] = self._db.execute("PRAGMA user_version").fetchone()
        if version > _SCHEMA_VERSION:
            raise ArchiveError("the archive was written by a newer version of the server")
        if version == 0:
            self._db.executescript(
                f"BEGIN; {_SCHEMA} PRAGMA user_version = {_SCHEMA_VERSION}; COMMIT;"
            )

    @contextmanager
    def _transaction(self) -> Generator[None]:
        """Write everything or nothing. Messages of SQLite could quote content, so they are cut."""
        try:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise
        except sqlite3.Error as error:
            raise ArchiveError(f"writing failed: {type(error).__name__}") from None

    # --- Catalog -----------------------------------------------------------------------------

    def apply_list(
        self, matches: Sequence[Match], *, complete: bool, at: datetime
    ) -> list[CatalogRecord | None]:
        """Take over a list of the portal. Gives the record of each match, None for ambiguous ones.

        Only a complete list tells that a notice is no longer posted.
        """
        ids: list[str | None] = []
        with self._transaction():
            before = {row["id"] for row in self._db.execute("SELECT id FROM notices")}
            unconfirmed: set[str] = set()
            for found in matches:
                match found:
                    case Certain(entry, record):
                        self._update_notice(record.id, entry, PostingStatus.POSTED, at)
                        ids.append(record.id)
                    case Unseen(entry):
                        ids.append(self._insert_notice(entry, PostingStatus.POSTED, at))
                    case Ambiguous(_, candidates):
                        unconfirmed.update(record.id for record in candidates)
                        ids.append(None)
            for notice_id in unconfirmed:
                self._set_status(notice_id, PostingStatus.UNCONFIRMED)
            if complete:
                for notice_id in before - unconfirmed - set(ids):
                    self._set_status(notice_id, PostingStatus.REMOVED)
                self._set_state(LAST_COMPLETE_LIST, _text(at))
        return [self._record(notice_id) if notice_id else None for notice_id in ids]

    def settle(
        self, entry: ListEntry, notice_id: str | None, *, alone: bool, at: datetime
    ) -> CatalogRecord:
        """Record which notice an ambiguous entry is, once its content is known.

        Without an identifier it is a notice of its own. `alone` tells that no other entry of the
        list shares its key; otherwise it stays unconfirmed, so that a later list with only one of
        them is not mistaken for this one.
        """
        status = PostingStatus.POSTED if alone else PostingStatus.UNCONFIRMED
        with self._transaction():
            if notice_id is None:
                notice_id = self._insert_notice(entry, status, at)
            else:
                self._update_notice(notice_id, entry, status, at)
        return self._record(notice_id)

    def records(self) -> list[CatalogRecord]:
        return [
            _catalog_record(row) for row in self._db.execute(f"{_RECORDS} ORDER BY notices.rowid")
        ]

    def _record(self, notice_id: str) -> CatalogRecord:
        row = self._db.execute(f"{_RECORDS} WHERE notices.id = ?", (notice_id,)).fetchone()
        if row is None:
            raise KeyError(notice_id)
        return _catalog_record(row)

    def _insert_notice(self, entry: ListEntry, status: PostingStatus, at: datetime) -> str:
        notice_id = f"n-{secrets.token_hex(6)}"
        self._db.execute(
            "INSERT INTO notices VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                notice_id,
                list_key(entry),
                entry.title,
                entry.posted_on and entry.posted_on.isoformat(),
                entry.attention,
                entry.unread,
                status,
                _text(at),
                _text(at),
            ),
        )
        return notice_id

    def _update_notice(
        self, notice_id: str, entry: ListEntry, status: PostingStatus, at: datetime
    ) -> None:
        self._db.execute(
            "UPDATE notices SET title = ?, attention = ?, unread = ?, posting_status = ?,"
            " last_seen_at = ? WHERE id = ?",
            (entry.title, entry.attention, entry.unread, status, _text(at), notice_id),
        )

    def _set_status(self, notice_id: str, status: PostingStatus) -> None:
        self._db.execute("UPDATE notices SET posting_status = ? WHERE id = ?", (status, notice_id))

    # --- State that survives a restart -------------------------------------------------------

    def get(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row and row["value"]

    def set(self, key: str, value: str | None) -> None:
        with self._transaction():
            self._set_state(key, value)

    def _set_state(self, key: str, value: str | None) -> None:
        if value is None:
            self._db.execute("DELETE FROM state WHERE key = ?", (key,))
        else:
            self._db.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (key, value))

    def log_request(self, at: datetime) -> None:
        with self._transaction():
            self._db.execute("DELETE FROM portal_requests WHERE sent_at <= ?", (_text(at - _HOUR),))
            self._db.execute("INSERT INTO portal_requests VALUES (?)", (_text(at),))

    def requests_since(self, at: datetime) -> list[datetime]:
        rows = self._db.execute(
            "SELECT sent_at FROM portal_requests WHERE sent_at > ? ORDER BY sent_at", (_text(at),)
        )
        return [datetime.fromisoformat(row["sent_at"]) for row in rows]

    # --- Notices that must become unread again -----------------------------------------------

    def journal_add(self, notice_id: str, list_key: str) -> None:
        """Note that an unread notice is about to be opened. A provisional identifier is fine."""
        with self._transaction():
            self._db.execute(
                "INSERT OR IGNORE INTO restore_journal VALUES (?, ?, ?)",
                (notice_id, list_key, _text(self._clock.now())),
            )

    def journal(self) -> list[JournalEntry]:
        rows = self._db.execute("SELECT * FROM restore_journal ORDER BY rowid")
        return [
            JournalEntry(
                row["notice_id"], row["list_key"], datetime.fromisoformat(row["opened_at"])
            )
            for row in rows
        ]

    def journal_remove(self, notice_id: str) -> None:
        with self._transaction():
            self._db.execute("DELETE FROM restore_journal WHERE notice_id = ?", (notice_id,))


def _text(at: datetime) -> str:
    """Times in one format, so that their order as text is their order in time."""
    return at.astimezone(JST).isoformat(timespec="microseconds")


def _catalog_record(row: sqlite3.Row) -> CatalogRecord:
    return CatalogRecord(
        id=row["id"],
        list_key=row["list_key"],
        title=row["title"],
        posted_on=row["posted_on"] and date.fromisoformat(row["posted_on"]),
        attention=bool(row["attention"]),
        unread=None if row["unread"] is None else bool(row["unread"]),
        posting_status=PostingStatus(row["posting_status"]),
        first_seen_at=datetime.fromisoformat(row["first_seen_at"]),
        last_seen_at=datetime.fromisoformat(row["last_seen_at"]),
        latest_version=row["number"],
        content_fetched_at=row["fetched_at"] and datetime.fromisoformat(row["fetched_at"]),
    )
