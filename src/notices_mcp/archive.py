"""The only owner of the storage: catalog, versions, files, and state that survives a restart."""

import errno
import hashlib
import os
import secrets
import shutil
import sqlite3
from collections import Counter
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO, Self

from notices_mcp.matching import list_key, pair_attachments, text_hash
from notices_mcp.models import (
    JST,
    Ambiguous,
    AttachmentStatus,
    AttachmentTooLarge,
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

MEGABYTE = 1_000_000

_HOUR = timedelta(hours=1)
_DISK_RESERVE = 50 * MEGABYTE  # keeps the catalog, the journal, and the login state writable
_SPOOL_SECONDS = 30 * 60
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
    position INTEGER NOT NULL,
    total INTEGER NOT NULL,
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
class Limits:
    archive_bytes: int = 1000 * MEGABYTE
    file_bytes: int = 0  # 0 means unlimited
    spool_bytes: int = 128 * MEGABYTE


@dataclass(frozen=True, slots=True)
class CapacityStatus:
    usage_bytes: int
    limit_bytes: int
    limit_reached: bool
    disk_full: bool

    @property
    def stopped(self) -> bool:
        return self.limit_reached or self.disk_full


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
    version: StoredVersion | None  # None if it could not be archived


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
    received_at: datetime | None = None  # of a temporary copy

    def read(self, offset: int, length: int) -> bytes:
        with self.path.open("rb") as file:
            file.seek(offset)
            return file.read(length)


class _Refused(Exception):
    def __init__(self, status: AttachmentStatus) -> None:
        super().__init__(status)
        self.status = status


def new_attachment_id() -> str:
    return f"a-{secrets.token_hex(6)}"


class Archive:
    """Implements StateStore. One process opens it at a time.

    Only with `beside_server` a second one may use it, and then only as a StateStore.
    """

    def __init__(
        self,
        directory: Path,
        clock: Clock,
        limits: Limits | None = None,
        *,
        free_space: Callable[[], int] | None = None,
        beside_server: bool = False,
    ) -> None:
        self._clock = clock
        self._limits = limits or Limits()
        self._free_space = free_space or (lambda: shutil.disk_usage(directory).free)
        self._blobs = directory / "blobs"
        self._cache = directory / "cache"
        with suppress(PermissionError):  # a mounted directory may belong to somebody else
            directory.chmod(0o700)
        self._database = directory / "archive.db"
        self._database.touch(mode=0o600)
        self._db = sqlite3.connect(self._database, autocommit=True)
        try:
            self._prepare_schema()
        except BaseException:
            self._db.close()
            raise
        if not beside_server:
            shutil.rmtree(self._cache, ignore_errors=True)
        for path in (self._blobs, self._cache):
            path.mkdir(mode=0o700, exist_ok=True)
        self._stored_bytes = sum(path.stat().st_size for path in self._blobs.glob("*/*"))
        self._limit_reached = self._usage() >= self._limits.archive_bytes
        self._missing_space = 0  # what the last item needed that did not fit on the disk
        self._spool = _Spool(clock, self._limits.spool_bytes)

    def close(self) -> None:
        self._spool.close()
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

        Only a complete list tells that a notice is no longer posted, or that an entry which could
        be a known notice is not simply that one.
        """
        ids: list[str | None] = []
        with self._transaction():
            before = {row["id"] for row in self._db.execute("SELECT id FROM notices")}
            claims = Counter[str]()  # entries that could be a notice
            for found in matches:
                match found:
                    case Certain(entry, record):
                        self._update_notice(record.id, entry, PostingStatus.POSTED, at)
                        ids.append(record.id)
                    case Unseen(entry):
                        ids.append(self._insert_notice(entry, PostingStatus.POSTED, at))
                    case Ambiguous(_, candidates):
                        claims.update(record.id for record in candidates)
                        ids.append(None)
            for notice_id, entries in claims.items():
                if complete or entries > 1:
                    self._set_status(notice_id, PostingStatus.UNCONFIRMED)
            if complete:
                for notice_id in before - claims.keys() - set(ids):
                    self._set_status(notice_id, PostingStatus.REMOVED)
                self._set_state(LAST_COMPLETE_LIST, _text(at))
        return [self._record(notice_id) if notice_id else None for notice_id in ids]

    def settle(
        self, entry: ListEntry, notice_id: str | None, *, alone: bool, at: datetime
    ) -> CatalogRecord:
        """Record which notice an ambiguous entry is, once its content is known.

        Without an identifier it is a notice of its own. `alone` tells that no other entry of the
        list shares its key; otherwise it stays unconfirmed, so that a later list with only one of
        them is not mistaken for this one. If it is alone, other records of the key without any
        content are dropped: they stood for this notice, and would keep it ambiguous forever.
        """
        status = PostingStatus.POSTED if alone else PostingStatus.UNCONFIRMED
        with self._transaction():
            if notice_id is None:
                notice_id = self._insert_notice(entry, status, at)
            else:
                self._update_notice(notice_id, entry, status, at)
            if alone:
                self._db.execute(
                    "DELETE FROM notices WHERE list_key = ? AND id != ?"
                    " AND id NOT IN (SELECT notice_id FROM versions)",
                    (list_key(entry), notice_id),
                )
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

    def version_of(self, attachment_id: str) -> StoredVersion | None:
        """The complete version that an attachment belongs to."""
        return self._version(
            "complete AND (notice_id, number) IN"
            " (SELECT notice_id, version FROM attachments WHERE id = ?)",
            attachment_id,
        )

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
        if latest and pairs is not None and draft.complete:
            with self._transaction():
                self._delete_incomplete(notice_id)
                self._confirm_version(latest, pairs, draft.fetched_at)
            return SaveResult(Change.UNCHANGED, self.version(notice_id))
        change = None
        if draft.complete:
            change = Change.UPDATED if latest else Change.FIRST_FETCH
        size = _size(draft)
        if not self._has_room(size, more=size):
            return SaveResult(change, None)
        with self._transaction():
            self._delete_incomplete(notice_id)
            number = self._insert_version(notice_id, draft)
        return SaveResult(change, self._version("notice_id = ? AND number = ?", notice_id, number))

    def _delete_incomplete(self, notice_id: str) -> None:
        self._db.execute("DELETE FROM versions WHERE notice_id = ? AND NOT complete", (notice_id,))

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
                    file.sha256 if file.status is AttachmentStatus.ARCHIVED else None,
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
        if all(fetched.sha256 for known, fetched in pairs if known.sha256):
            self._db.execute(
                "UPDATE versions SET confirmed_at = ? WHERE notice_id = ? AND number = ?",
                (_text(at), version.notice_id, version.number),
            )
        for known, fetched in pairs:
            if known.sha256 is None and fetched.status is AttachmentStatus.ARCHIVED:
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

    async def store_blob(self, stream: ByteStream) -> StoredBlob | AttachmentStatus:
        """Keep a file under its hash, or tell why it is not archived.

        It appears under its hash only when it is whole and on the disk.
        """
        staged = self._cache / secrets.token_hex(8)
        try:
            sha256, size = await _receive(stream, staged, self._check_file)
            target = self._blob(sha256)
            if not target.exists():
                if not self._has_room(size, more=0):
                    return AttachmentStatus.CAPACITY
                target.parent.mkdir(mode=0o700, exist_ok=True)
                staged.rename(target)
                self._stored_bytes += size
                for directory in (target.parent, self._blobs):
                    _sync_directory(directory)
        except _Refused as refusal:
            return refusal.status
        except OSError as error:
            if error.errno not in (errno.ENOSPC, errno.EDQUOT):
                raise
            # The disk may still report free space, so wait until it reports more than now.
            self._missing_space = max(1, self._free_space() - _DISK_RESERVE + 1)
            return AttachmentStatus.CAPACITY
        finally:
            staged.unlink(missing_ok=True)
        return StoredBlob(sha256, size, stream.media_type)

    def _check_file(self, size: int, more: int) -> None:
        if 0 < self._limits.file_bytes < size:
            raise _Refused(AttachmentStatus.TOO_LARGE)
        # The limit of the archive waits for the hash if the file may be there already.
        fits = self._disk_takes if size <= self._stored_bytes else self._has_room
        if self.capacity().stopped or not fits(size, more=more):
            raise _Refused(AttachmentStatus.CAPACITY)

    async def spool(self, attachment_id: str, stream: ByteStream) -> ContentHandle:
        """Keep a temporary copy of a file that is not archived."""
        return await self._spool.add(attachment_id, stream)

    def open_content(self, attachment_id: str) -> ContentHandle | None:
        """The archived file, or else its temporary copy."""
        row = self._db.execute(
            "SELECT sha256 FROM attachments WHERE id = ?", (attachment_id,)
        ).fetchone()
        if row and row["sha256"]:
            path = self._blob(row["sha256"])
            if path.exists():
                return ContentHandle(path, row["sha256"], path.stat().st_size)
        return self._spool.get(attachment_id)

    def _blob(self, sha256: str) -> Path:
        return self._blobs / sha256[:2] / sha256

    # --- Capacity ----------------------------------------------------------------------------

    def capacity(self) -> CapacityStatus:
        """Whether archiving is stopped, and why.

        The limit stops it until the next start, a full disk only until the item would fit.
        """
        if self._free_space() - self._missing_space >= _DISK_RESERVE:
            self._missing_space = 0
            disk_full = False
        else:
            disk_full = True
        return CapacityStatus(
            self._usage(), self._limits.archive_bytes, self._limit_reached, disk_full
        )

    def _usage(self) -> int:
        return self._database.stat().st_size + self._stored_bytes

    def _has_room(self, size: int, *, more: int) -> bool:
        """Whether an item of `size` fits, of which `more` is not on the disk yet."""
        if self.capacity().stopped:
            return False
        if self._usage() + size > self._limits.archive_bytes:
            self._limit_reached = True
            return False
        return self._disk_takes(size, more=more)

    def _disk_takes(self, size: int, *, more: int) -> bool:
        if self._free_space() - more >= _DISK_RESERVE:
            return True
        self._missing_space = size
        return False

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

    def journal_add(self, notice_id: str, list_key: str, position: int, total: int) -> None:
        """Note that an unread notice is about to be opened. A provisional identifier is fine.

        `position` and `total` tell it apart from others of the list with the same key.
        """
        with self._transaction():
            self._db.execute(
                "INSERT OR IGNORE INTO restore_journal VALUES (?, ?, ?, ?, ?)",
                (notice_id, list_key, position, total, _text(self._clock.now())),
            )

    def journal(self) -> list[JournalEntry]:
        rows = self._db.execute("SELECT * FROM restore_journal ORDER BY rowid")
        return [
            JournalEntry(
                notice_id=row["notice_id"],
                list_key=row["list_key"],
                position=row["position"],
                total=row["total"],
                opened_at=datetime.fromisoformat(row["opened_at"]),
            )
            for row in rows
        ]

    def journal_remove(self, notice_id: str) -> None:
        with self._transaction():
            self._db.execute("DELETE FROM restore_journal WHERE notice_id = ?", (notice_id,))


class _Spool:
    """Temporary copies, so that the parts of one download need no further portal requests."""

    def __init__(self, clock: Clock, limit: int) -> None:
        self._clock = clock
        self._limit = limit
        self._directory = TemporaryDirectory(prefix="notices-")
        self._copies: dict[str, tuple[ContentHandle, float]] = {}  # oldest first

    def close(self) -> None:
        self._directory.cleanup()

    async def add(self, attachment_id: str, stream: ByteStream) -> ContentHandle:
        path = Path(self._directory.name) / secrets.token_hex(8)
        try:
            sha256, size = await _receive(stream, path, self._make_room)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        self._remove(attachment_id)
        copy = ContentHandle(path, sha256, size, self._clock.now())
        self._copies[attachment_id] = (copy, self._clock.monotonic() + _SPOOL_SECONDS)
        return copy

    def get(self, attachment_id: str) -> ContentHandle | None:
        self._remove_expired()
        found = self._copies.get(attachment_id)
        return found and found[0]

    def _make_room(self, size: int, _: int) -> None:
        if size > self._limit:
            raise AttachmentTooLarge("the file is larger than the space for temporary copies")
        self._remove_expired()
        while sum(copy.size for copy, _ in self._copies.values()) + size > self._limit:
            self._remove(next(iter(self._copies)))

    def _remove_expired(self) -> None:
        now = self._clock.monotonic()
        for attachment_id in [key for key, (_, end) in self._copies.items() if end <= now]:
            self._remove(attachment_id)

    def _remove(self, attachment_id: str) -> None:
        if found := self._copies.pop(attachment_id, None):
            found[0].path.unlink(missing_ok=True)


async def _receive(
    stream: ByteStream, path: Path, check: Callable[[int, int], None]
) -> tuple[str, int]:
    """Write a download to the disk and give its hash and size.

    `check` gets the size so far and the part of it that is still to be written. It raises if the
    file must not be kept.
    """
    if stream.size:
        check(stream.size, stream.size)
    digest, size = hashlib.sha256(), 0
    with _create(path) as file:
        async for chunk in stream.chunks():
            size += len(chunk)
            check(size, len(chunk))
            file.write(chunk)
            digest.update(chunk)
        file.flush()
        os.fsync(file.fileno())
    return digest.hexdigest(), size


def _size(draft: VersionDraft) -> int:
    """About how much a version adds to the database."""
    texts = (draft.body_html, draft.content.body_text, draft.content.title)
    return sum(len(text.encode()) for text in texts) + 1000 * (1 + len(draft.content.attachments))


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
