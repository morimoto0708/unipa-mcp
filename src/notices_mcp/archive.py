"""The only owner of the storage: catalog, versions, files, and state that survives a restart."""

import hashlib
import os
import secrets
import shutil
import sqlite3
from collections.abc import Generator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, Self

from notices_mcp.matching import list_key, pair_attachments, text_hash
from notices_mcp.models import (
    JST,
    Ambiguous,
    AttachmentStatus,
    ByteStream,
    CatalogRecord,
    Certain,
    Change,
    Clock,
    JournalEntry,
    ListEntry,
    Match,
    Period,
    PostingStatus,
    StoredAttachment,
    StoredVersion,
    Unseen,
    VersionContent,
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


@dataclass(frozen=True, slots=True)
class VersionDraft:
    """A fetched notice. It is incomplete while some of its attachments still have to come."""

    content: VersionContent
    body_html: str
    complete: bool
    fetched_at: datetime


@dataclass(frozen=True, slots=True)
class SaveResult:
    change: Change | None  # None for an incomplete version
    version: StoredVersion


@dataclass(frozen=True, slots=True)
class StoredBlob:
    sha256: str
    size: int
    media_type: str


@dataclass(frozen=True, slots=True)
class ContentHandle:
    path: Path
    sha256: str
    size: int

    def read(self, offset: int, length: int) -> bytes:
        with self.path.open("rb") as file:
            file.seek(offset)
            return file.read(length)


def new_attachment_id() -> str:
    return f"a-{secrets.token_hex(6)}"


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

    # --- Versions ----------------------------------------------------------------------------

    def version(self, notice_id: str, number: int | None = None) -> StoredVersion | None:
        """A complete version, the latest one by default."""
        return self._version(
            "notice_id = ? AND complete AND number = coalesce(?, number)", notice_id, number
        )

    def incomplete_version(self, notice_id: str) -> StoredVersion | None:
        return self._version("notice_id = ? AND NOT complete", notice_id)

    def versions(self, notice_id: str) -> list[tuple[int, datetime]]:
        """Number and time of each complete version, oldest first."""
        rows = self._db.execute(
            "SELECT number, fetched_at FROM versions WHERE notice_id = ? AND complete"
            " ORDER BY number",
            (notice_id,),
        )
        return [(row["number"], datetime.fromisoformat(row["fetched_at"])) for row in rows]

    def save_version(self, notice_id: str, draft: VersionDraft) -> SaveResult:
        """Keep a fetched notice. Its files must have been stored before.

        If nothing has changed, the known version stays, and only files that it lacked are added.
        """
        latest = self.version(notice_id)
        pairs = None
        if latest and text_hash(latest.content) == text_hash(draft.content):
            pairs = pair_attachments(latest.content, draft.content)
        with self._transaction():
            self._db.execute(
                "DELETE FROM versions WHERE notice_id = ? AND NOT complete", (notice_id,)
            )
            if not draft.complete:
                change = None
            elif latest is None:
                change = Change.FIRST_FETCH
            elif pairs is None:
                change = Change.UPDATED
            else:
                change = Change.UNCHANGED
            if latest and pairs is not None and change is Change.UNCHANGED:
                number = latest.number
                self._confirm_version(latest, pairs, draft.fetched_at)
            else:
                number = self._insert_version(notice_id, draft)
        saved = self._version("notice_id = ? AND number = ?", notice_id, number)
        assert saved is not None  # noqa: S101  it has just been written
        return SaveResult(change, saved)

    def _insert_version(self, notice_id: str, draft: VersionDraft) -> int:
        content = draft.content
        [number] = self._db.execute(
            "SELECT coalesce(max(number), 0) + 1 FROM versions WHERE notice_id = ?", (notice_id,)
        ).fetchone()
        self._db.execute(
            "INSERT INTO versions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                notice_id,
                number,
                draft.complete,
                text_hash(content),
                content.title,
                content.body_text,
                draft.body_html,
                content.sender,
                content.category,
                content.period.start,
                content.period.end,
                _text(draft.fetched_at),
                _text(draft.fetched_at),
            ),
        )
        self._db.executemany(
            "INSERT INTO attachments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    file.id,
                    notice_id,
                    number,
                    position,
                    file.file_name,
                    file.media_type,
                    file.size,
                    file.displayed_size,
                    file.sha256,
                    file.status,
                )
                for position, file in enumerate(content.attachments)
            ],
        )
        return number

    def _confirm_version(
        self,
        version: StoredVersion,
        pairs: Sequence[tuple[StoredAttachment, StoredAttachment]],
        at: datetime,
    ) -> None:
        self._db.execute(
            "UPDATE versions SET confirmed_at = ? WHERE notice_id = ? AND number = ?",
            (_text(at), version.notice_id, version.number),
        )
        for known, fetched in pairs:
            if known.sha256 is None and fetched.sha256 is not None:
                self._db.execute(
                    "UPDATE attachments SET media_type = ?, size = ?, sha256 = ?, status = ?"
                    " WHERE id = ?",
                    (
                        fetched.media_type,
                        fetched.size,
                        fetched.sha256,
                        AttachmentStatus.ARCHIVED,
                        known.id,
                    ),
                )

    def _version(self, condition: str, *values: object) -> StoredVersion | None:
        row = self._db.execute(
            f"SELECT * FROM versions WHERE {condition} ORDER BY number DESC LIMIT 1",  # noqa: S608
            values,
        ).fetchone()
        if row is None:
            return None
        files = self._db.execute(
            "SELECT * FROM attachments WHERE notice_id = ? AND version = ? ORDER BY position",
            (row["notice_id"], row["number"]),
        )
        return StoredVersion(
            notice_id=row["notice_id"],
            number=row["number"],
            content=VersionContent(
                title=row["title"],
                body_text=row["body_text"],
                sender=row["sender"],
                category=row["category"],
                period=Period(row["period_start"], row["period_end"]),
                attachments=tuple(_stored_attachment(file) for file in files),
            ),
            body_html=row["body_html"],
            complete=bool(row["complete"]),
            fetched_at=datetime.fromisoformat(row["fetched_at"]),
            confirmed_at=datetime.fromisoformat(row["confirmed_at"]),
        )

    # --- Files -------------------------------------------------------------------------------

    async def store_blob(self, stream: ByteStream) -> StoredBlob:
        """Keep a file under its hash. It appears there only when it is whole and on the disk."""
        staged = self._staging / secrets.token_hex(8)
        try:
            digest, size = hashlib.sha256(), 0
            with _create(staged) as file:
                async for chunk in stream.chunks():
                    file.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
                file.flush()
                os.fsync(file.fileno())
            target = self._blob(digest.hexdigest())
            if not target.exists():
                target.parent.mkdir(mode=0o700, exist_ok=True)
                staged.rename(target)
                for directory in (target.parent, self._blobs):
                    _sync_directory(directory)
        finally:
            staged.unlink(missing_ok=True)
        return StoredBlob(digest.hexdigest(), size, stream.media_type)

    def open_content(self, attachment_id: str) -> ContentHandle | None:
        row = self._db.execute(
            "SELECT sha256 FROM attachments WHERE id = ?", (attachment_id,)
        ).fetchone()
        if row is None or row["sha256"] is None:
            return None
        path = self._blob(row["sha256"])
        return ContentHandle(path, row["sha256"], path.stat().st_size) if path.exists() else None

    def _blob(self, sha256: str) -> Path:
        return self._blobs / sha256[:2] / sha256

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


def _create(path: Path) -> BinaryIO:
    """A new file that only its owner can read."""
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def _sync_directory(path: Path) -> None:
    """Make sure that a renamed file is still there after a power failure."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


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


def _stored_attachment(row: sqlite3.Row) -> StoredAttachment:
    return StoredAttachment(
        id=row["id"],
        file_name=row["file_name"],
        media_type=row["media_type"],
        size=row["size"],
        displayed_size=row["displayed_size"],
        sha256=row["sha256"],
        status=AttachmentStatus(row["status"]),
    )
