"""Answers the tools from the archive and the portal."""

import asyncio
import logging
import mimetypes
import secrets
import unicodedata
from collections import Counter, deque
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Coroutine,
    Generator,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Any, Literal, NamedTuple

from notices_mcp.archive import (
    LAST_COMPLETE_LIST,
    MEGABYTE,
    Archive,
    ArchiveError,
    ContentHandle,
    StoredBlob,
    VersionDraft,
    new_attachment_id,
)
from notices_mcp.board import NoticeBoard, UnreadMode
from notices_mcp.matching import (
    list_key,
    match,
    same_content,
    same_files,
    surely_same,
    text_hash,
)
from notices_mcp.models import (
    Alert,
    AlertCode,
    AttachmentFailed,
    AttachmentLink,
    AttachmentStatus,
    AttachmentTooLarge,
    CallContext,
    CatalogRecord,
    Certain,
    Change,
    Clock,
    CursorExpired,
    Deadline,
    DeadlineReached,
    ErrorCode,
    Failure,
    HourlyLimitReached,
    IdentityMismatch,
    IdentityUnconfirmed,
    InvalidArguments,
    ListEntry,
    LoginStopped,
    NoLongerPosted,
    NoticeDetail,
    NoticesError,
    PortalUnavailable,
    PostingStatus,
    SessionExpired,
    SessionFailed,
    StoredAttachment,
    StoredVersion,
    UnreadNotRestored,
    UnreadProtected,
    VersionContent,
)
from notices_mcp.pacer import Pacer
from notices_mcp.session import DownloadStream, PortalSession

_MAX_IDS = 10
_MAX_SNAPSHOTS = 8
_SNAPSHOT_SECONDS = 30 * 60
_MAX_UNARCHIVED = 50
_RESUME_WITHIN = timedelta(minutes=15)

# What a call may still have to send to make its opened notices unread again: two lists, one
# request for each notice, and a new login if the session was lost.
_LIST_REQUESTS = 4
_LOGIN_REQUESTS = 6  # with the one that shows that it is necessary
_STEP_REQUESTS = 2  # to open a notice, or to fetch a file

# After these, further requests of the same call would fail as well.
_LASTING = (DeadlineReached, HourlyLimitReached, LoginStopped, SessionExpired, SessionFailed)

_logger = logging.getLogger(__name__)


# --- Questions and answers -----------------------------------------------------------------


class PortalStatus(StrEnum):
    CURRENT = "current"
    STALE = "stale"  # the portal's list could not be checked, or not completely
    NOT_ACCESSED = "not_accessed"


@dataclass(frozen=True, slots=True)
class PortalReport:
    """How far an answer reflects the portal."""

    status: PortalStatus
    list_checked_at: datetime | None  # the last time that the whole list was read
    reason: ErrorCode | None = None
    available_at: datetime | None = None  # when the hourly limit allows the next request


@dataclass(frozen=True, slots=True)
class ListQuery:
    title_contains: str | None = None
    unread_only: bool = False
    posting: Literal["all", "posted", "removed"] = "all"
    limit: int = 100
    cursor: str | None = None


@dataclass(frozen=True, slots=True)
class ListedNotice:
    id: str
    title: str
    posted_on: date | None
    unread: bool | None
    attention: bool
    first_seen_at: datetime
    posting_status: PostingStatus
    archived: bool
    content_fetched_at: datetime | None


@dataclass(frozen=True, slots=True)
class ListResult:
    portal: PortalReport
    notices: tuple[ListedNotice, ...]
    total: int  # of all parts
    cursor: str  # of this part
    next_cursor: str | None
    failures: tuple[Failure, ...] = ()  # notices that an earlier call left marked as read

    def shortened(self, count: int) -> ListResult:
        """Only the first `count` notices, at least one; the next part goes on after them."""
        if count >= len(self.notices):
            return self
        key, _, offset = self.cursor.rpartition(".")
        return replace(
            self, notices=self.notices[:count], next_cursor=f"{key}.{int(offset) + count}"
        )


class Source(StrEnum):
    ARCHIVE = "archive"
    PORTAL = "portal"


@dataclass(frozen=True, slots=True)
class NoticeQuery:
    ids: tuple[str, ...]
    force: bool = False  # fetch from the portal even what is archived
    version: int | None = None


@dataclass(frozen=True, slots=True)
class ReturnedNotice:
    requested_id: str
    id: str
    content: VersionContent
    fetched_at: datetime
    confirmed_at: datetime  # the last time that the portal showed the same, with the same files
    source: Source
    change: Change | None  # None if nothing was compared
    version: int | None  # None if it is not archived
    versions: tuple[tuple[int, datetime], ...]
    posting_status: PostingStatus


@dataclass(frozen=True, slots=True)
class NoticeResult:
    """A notice may have a failure as well, for example if only its archived text is left."""

    portal: PortalReport
    notices: tuple[ReturnedNotice, ...]
    failures: tuple[Failure, ...]


@dataclass(frozen=True, slots=True)
class AttachmentQuery:
    id: str


@dataclass(frozen=True, slots=True)
class ReturnedAttachment:
    id: str
    file_name: str
    media_type: str
    content: ContentHandle
    source: Source
    confirmed_at: datetime  # the last time that the portal had the same file


@dataclass(frozen=True, slots=True)
class AttachmentResult:
    portal: PortalReport
    attachment: ReturnedAttachment | None
    failures: tuple[Failure, ...]


# --- What the service remembers ------------------------------------------------------------


class _NotStored(AttachmentFailed):
    """A file arrived, but the archive could not take it."""


class _Place(NamedTuple):
    """Finds an entry again on a newer list, as long as the number of like entries is the same."""

    key: str
    position: int
    total: int


@dataclass(frozen=True, slots=True)
class _Provisional:
    """Stands for an entry until it is known which notice it is."""

    id: str
    first_seen_at: datetime


@dataclass(frozen=True, slots=True)
class _Posted:
    """An entry of the list. Without a record it is not known which notice it is."""

    id: str
    place: _Place
    alone: bool  # whether the list surely has no other entry like this one
    entry: ListEntry
    record: CatalogRecord | None
    first_seen_at: datetime


@dataclass(frozen=True, slots=True)
class _Wanted:
    """A valid identifier of a request: of a notice in the catalog, or a provisional one."""

    id: str
    record: CatalogRecord | None
    place: _Place | None


@dataclass(frozen=True, slots=True)
class _Listing:
    posted: tuple[_Posted, ...]
    complete: bool
    checked_at: datetime

    def find(self, wanted: _Wanted) -> _Posted:
        """The entry of a requested notice, or the reason why there is none."""
        if wanted.place:
            for item in self.posted:
                if item.place == wanted.place:
                    return item
            raise IdentityUnconfirmed(
                "the notices with this title have changed; get new identifiers from list_notices"
            )
        for item in self.posted:
            if item.id == wanted.id:
                return item
        if wanted.record and any(item.place.key == wanted.record.list_key for item in self.posted):
            raise IdentityUnconfirmed(
                "the portal shows a notice that could be this one or another; request the"
                " identifier that list_notices gives for it"
            )
        if not self.complete:
            raise PortalUnavailable("the portal did not show its whole list")
        raise NoLongerPosted("the notice is no longer on the portal")

    def possible(self, wanted: _Wanted) -> list[_Posted]:
        """All entries that a notice could be. Its content has to tell which one it is."""
        try:
            return [self.find(wanted)]
        except IdentityUnconfirmed:
            key = wanted.place.key if wanted.place else wanted.record and wanted.record.list_key
            return [item for item in self.posted if item.place.key == key]


@dataclass(slots=True)
class _Answer:
    """What a call has collected so far, by requested identifier."""

    found: dict[str, ReturnedNotice] = field(default_factory=dict[str, ReturnedNotice])
    failures: list[Failure] = field(default_factory=list[Failure])
    attachment: ReturnedAttachment | None = None
    available_at: datetime | None = None  # when the hourly limit allows to go on

    def fail(self, notice_id: str, code: ErrorCode, message: str) -> None:
        self.failures.append(
            Failure(notice_id, code, message, retry=code is ErrorCode.NOT_COMPLETED)
        )

    def fail_with(self, notice_id: str, error: NoticesError) -> None:
        message = str(error)
        if isinstance(error, HourlyLimitReached):
            self.available_at = error.available_at
        if isinstance(error, DeadlineReached):
            message = f"{message}; repeat the call with this identifier to go on"
        self.fail(notice_id, error.code, message)


@dataclass(frozen=True, slots=True)
class _ListCheck:
    """The outcome of a check, which simultaneous calls share."""

    listing: _Listing | None
    portal: PortalReport
    failures: tuple[Failure, ...]


@dataclass(frozen=True, slots=True)
class _File:
    """An attachment that is known, with the notice as it was when the file was seen."""

    file: StoredAttachment
    position: int  # among the files of the notice that look the same
    notice: _Wanted
    draft: VersionDraft  # its files are those that are known

    @property
    def content(self) -> VersionContent:
        return self.draft.content


@dataclass(slots=True)
class _Visit:
    """The work of one call on the portal. The deadline in `call` is that of the current step."""

    call: CallContext
    end: Deadline
    listing: _Listing
    answer: _Answer
    force: bool
    opened: int = 0
    received: int = 0


@dataclass(frozen=True, slots=True)
class _Snapshot:
    """A list as it was returned first, so that its further parts fit to each other."""

    notices: tuple[ListedNotice, ...]
    portal: PortalReport
    failures: tuple[Failure, ...]
    limit: int
    expires_at: float


@dataclass(frozen=True, slots=True)
class _Opened:
    """A notice that was unread and has to become so again."""

    reported_as: str
    place: _Place


class _Stray(NamedTuple):
    """A notice that was opened by mistake. The next list tells whether it is a new one."""

    reported_as: str
    title: str
    places: frozenset[_Place]  # of the entries with this title at that time


class NoticeService:
    def __init__(
        self,
        *,
        archive: Archive,
        session: PortalSession,
        board: NoticeBoard,
        pacer: Pacer,
        clock: Clock,
        response_seconds: float,
    ) -> None:
        self._archive = archive
        self._session = session
        self._board = board
        self._pacer = pacer
        self._clock = clock
        self._response_seconds = response_seconds
        self._tasks: set[asyncio.Task[Any]] = set()
        self._list_check: asyncio.Task[_ListCheck] | None = None
        self._snapshots: dict[str, _Snapshot] = {}  # oldest first
        self._provisional: dict[_Place, _Provisional] = {}
        self._interrupted: dict[str, VersionDraft] = {}  # by notice, with the files so far
        self._unarchived: dict[str, VersionDraft] = {}  # by notice, oldest first
        self._write_failed = False
        self._finishing = False
        self._pace = 0.0  # seconds per request, as measured with the latest list
        self._opened = {  # a copy of the journal, in case it cannot be written
            left.notice_id: _Opened(
                left.notice_id, _Place(left.list_key, left.position, left.total)
            )
            for left in archive.journal()
        }
        self._tried: set[str] = set()  # those of `_opened` that could not be restored so far
        self._restoring_fails = False  # for several notices, so more of them must not be opened
        self._strays: list[_Stray] = []
        self._given_up: list[str] = []  # not reported yet

    def restore_leftovers(self) -> None:
        """Start to make notices unread again that were open when the server was stopped."""
        if self._opened:
            self._start(self._restore_at_startup())

    def stop(self) -> None:
        """Let the running calls only make their notices unread again."""
        self._finishing = True
        self._session.stop_downloads()

    async def finish(self) -> None:
        """Stop, and wait until nothing uses the portal."""
        self.stop()
        if self._tasks:
            await asyncio.wait(self._tasks)

    # --- List --------------------------------------------------------------------------------

    async def list_notices(self, query: ListQuery) -> ListResult:
        if query.cursor is not None:
            if query != ListQuery(cursor=query.cursor):
                raise InvalidArguments("cursor cannot be combined with other arguments")
            return self._further_part(query.cursor)
        if query.limit < 1:
            raise InvalidArguments("limit must be at least 1")
        if self._list_check is None or self._list_check.done():
            self._list_check = self._start(self._check_list())
        checked = await _result_of(self._list_check)
        snapshot = _Snapshot(
            notices=tuple(
                notice for notice in self._merged(checked.listing) if _matches(notice, query)
            ),
            portal=checked.portal,
            failures=checked.failures,
            limit=query.limit,
            expires_at=self._clock.monotonic() + _SNAPSHOT_SECONDS,
        )
        key = secrets.token_hex(6)
        self._snapshots[key] = snapshot
        if len(self._snapshots) > _MAX_SNAPSHOTS:
            del self._snapshots[next(iter(self._snapshots))]
        return _part(key, snapshot, 0)

    def _further_part(self, cursor: str) -> ListResult:
        key, _, offset = cursor.rpartition(".")
        snapshot = self._snapshots.get(key)
        if (
            snapshot is None
            or snapshot.expires_at <= self._clock.monotonic()
            or not (offset.isascii() and offset.isdecimal() and len(offset) < 10)
            or int(offset) >= len(snapshot.notices)
        ):
            raise CursorExpired("the position is no longer valid; list again without a cursor")
        return _part(key, snapshot, int(offset))

    async def _check_list(self) -> _ListCheck:
        call = self._new_call()
        try:
            self._check_hourly_limit()
            async with self._pacer.lane(call.deadline):
                listing = await self._first_list(call)
                listing = await self._restore_open_ones(call, listing) or listing
        except NoticesError as error:
            return _ListCheck(None, self._stale(error.code), self._not_restored())
        return _ListCheck(listing, self._report(listing), self._not_restored())

    def _merged(self, listing: _Listing | None) -> list[ListedNotice]:
        """What the portal lists, and then what else is known, newest first."""
        posted = listing.posted if listing else ()
        shown = {item.id for item in posted}
        unidentified = {item.place.key for item in posted if item.record is None}
        known = self._archive.records()
        if listing and listing.complete and self._write_failed:  # the catalog may be outdated
            known = [
                replace(
                    record,
                    posting_status=PostingStatus.UNCONFIRMED
                    if record.list_key in unidentified
                    else PostingStatus.REMOVED,
                )
                for record in known
            ]
        others = [
            record
            for record in known
            if record.id not in shown
            and (
                record.latest_version is not None
                or (
                    record.posting_status is not PostingStatus.REMOVED
                    and record.list_key not in unidentified  # shown as an entry of the portal
                )
            )
        ]
        others.sort(key=lambda record: record.posted_on or date.min, reverse=True)
        return [*map(_listed, posted), *map(_known, others)]

    # --- Notices -----------------------------------------------------------------------------

    async def get_notices(self, query: NoticeQuery) -> NoticeResult:
        ids = tuple(dict.fromkeys(query.ids))
        if not 1 <= len(ids) <= _MAX_IDS:
            raise InvalidArguments(f"ids must have 1 to {_MAX_IDS} identifiers")
        if query.version is not None and len(ids) > 1:
            raise InvalidArguments("version needs exactly one identifier")
        if query.version is not None and query.force:
            raise InvalidArguments("force cannot be combined with version")
        answer = _Answer()
        to_fetch: list[_Wanted] = []
        for wanted in self._identify(ids, answer):
            stored = None
            if wanted.record and not query.force:
                stored = self._archived(wanted.id, wanted.record, query.version)
            if stored:
                answer.found[wanted.id] = stored
            elif query.version is not None:
                message = "this version does not exist; `versions` of the notice lists all of them"
                answer.fail(wanted.id, ErrorCode.INVALID_ARGUMENTS, message)
            else:
                to_fetch.append(wanted)
        portal = PortalReport(PortalStatus.NOT_ACCESSED, self._last_complete_list())
        if to_fetch:
            portal = await _result_of(self._start(self._fetch(to_fetch, answer, force=query.force)))
        notices = tuple(answer.found[each] for each in ids if each in answer.found)
        return NoticeResult(portal, notices, tuple(answer.failures))

    def _identify(self, ids: Sequence[str], answer: _Answer) -> list[_Wanted]:
        records = {record.id: record for record in self._archive.records()}
        places = {known.id: place for place, known in self._provisional.items()}
        known: list[_Wanted] = []
        for each in ids:
            if each in records or each in places:
                known.append(_Wanted(each, records.get(each), places.get(each)))
            else:
                message = "no notice has this identifier now; get a valid one from list_notices"
                answer.fail(each, ErrorCode.UNKNOWN_ID, message)
        return known

    def _archived(
        self, requested_id: str, record: CatalogRecord, number: int | None = None
    ) -> ReturnedNotice | None:
        if number is not None and number not in dict(self._archive.versions(record.id)):
            return None
        version = self._archive.version(record.id, number)
        return version and self._returned(requested_id, record, version, Source.ARCHIVE)

    def _returned(
        self,
        requested_id: str,
        record: CatalogRecord,
        version: StoredVersion,
        source: Source,
        change: Change | None = None,
    ) -> ReturnedNotice:
        return ReturnedNotice(
            requested_id=requested_id,
            id=record.id,
            content=version.content,
            fetched_at=version.fetched_at,
            confirmed_at=version.confirmed_at,
            source=source,
            change=change,
            version=version.number,
            versions=tuple(self._archive.versions(record.id)),
            posting_status=(
                PostingStatus.POSTED if source is Source.PORTAL else record.posting_status
            ),
        )

    async def _fetch(
        self, to_fetch: Sequence[_Wanted], answer: _Answer, *, force: bool
    ) -> PortalReport:
        try:
            portal = await self._visit(
                answer, lambda visit: self._fetch_each(visit, to_fetch), force=force
            )
        except NoticesError as error:  # there is no list
            for wanted in to_fetch:
                if wanted.record:
                    self._fall_back(wanted, error, answer)
                else:
                    message = "the portal is needed to find out which of like notices this is"
                    self._fall_back(wanted, IdentityUnconfirmed(message), answer)
            portal = self._stale(error.code)
        answer.failures.extend(self._not_restored())
        return portal

    async def _fetch_each(self, visit: _Visit, to_fetch: Sequence[_Wanted]) -> None:
        """Fetch one after the other. A failure concerns only one notice, unless it will last."""
        # What was cut off comes first, so that it has as much time as possible.
        waiting = deque(sorted(to_fetch, key=lambda wanted: wanted.id not in self._interrupted))
        renewed = False  # whether the session was already lost once
        outdated = False  # whether the list is of no use any more
        reason: NoticesError | None = None  # why nothing else can be fetched
        while waiting and reason is None:
            wanted = waiting[0]
            try:
                if outdated:
                    await self._renew_list(visit)
                    outdated = False
            except NoticesError as error:
                reason = error
                continue
            try:
                visit.answer.found[wanted.id] = await self._fetch_one(visit, wanted)
            except _LASTING as error:
                if isinstance(error, SessionExpired) and not renewed:
                    renewed = outdated = True
                else:
                    reason = error
                continue
            except NoticesError as error:
                self._fall_back(wanted, error, visit.answer)
                outdated = isinstance(error, IdentityMismatch)
            waiting.popleft()
        if reason:
            for left in waiting:
                self._fall_back(left, reason, visit.answer)

    async def _renew_list(self, visit: _Visit) -> None:
        self._keep_reserve(visit, _LOGIN_REQUESTS + _LIST_REQUESTS)
        visit.listing = await self._read_list(visit.call)

    async def _fetch_one(self, visit: _Visit, wanted: _Wanted) -> ReturnedNotice:
        item = visit.listing.find(wanted)
        if item.record and not visit.force:  # it may have become clear which notice it is
            stored = self._archived(wanted.id, item.record)
            if stored:
                return stored
        detail = await self._open(visit, item, wanted.id)
        draft = VersionDraft(_text_of(detail), detail.body_html, False, self._clock.now())
        known = self._received_before(item, draft.content)
        files: list[StoredAttachment] = []
        try:
            for link in detail.attachments:
                file = _take(known, link)
                if file is None:
                    try:
                        file = await self._receive(visit, link)
                    except AttachmentFailed:
                        file = _not_kept(link, AttachmentStatus.FAILED)
                files.append(file)
        except NoticesError:
            self._interrupt(item, _with_files(draft, files))
            raise
        draft = _with_files(replace(draft, complete=True), files)
        return self._keep(wanted, item, draft, visit.answer)

    async def _open(self, visit: _Visit, item: _Posted, reported_as: str) -> NoticeDetail:
        """Open a notice of the list. If it is unread, it becomes so again at the end."""
        if item.entry.unread and self._board.unread_mode is UnreadMode.UNAVAILABLE:
            raise UnreadProtected("the notice is unread, and there is no way to keep it so")
        if item.entry.unread and self._restoring_fails and self._opened:
            raise UnreadProtected(
                "the notice is unread, and the portal did not let the server make the last ones"
                " unread again; it opens no others until that works, which each call tries, or"
                " until the Student has marked the reported ones as unread on the portal"
            )
        self._keep_reserve(visit, opening=item.entry.unread)
        if item.entry.unread:
            self._note_opening(item, reported_as)
        visit.opened += 1
        try:
            return await self._board.open(item.entry, visit.call)
        except IdentityMismatch as error:
            for other in visit.listing.posted:
                if other.entry in error.affected:
                    self._note_opening(other, other.id)
            like = [each for each in visit.listing.posted if each.entry.title == error.title]
            if visit.listing.complete:
                places = frozenset(each.place for each in like)
                self._strays.append(_Stray(reported_as, error.title, places))
            elif not like:  # it may have been hidden, and the Student may have read it
                self._given_up.append(reported_as)
            raise

    def _interrupt(self, item: _Posted, draft: VersionDraft) -> None:
        """Remember the files that have arrived, so that nobody has to fetch them again."""
        self._interrupted = {
            notice_id: earlier
            for notice_id, earlier in self._interrupted.items()
            if self._is_recent(earlier)
        }
        self._interrupted[item.id] = draft
        if item.record:
            with self._writing():
                self._archive.save_version(item.record.id, draft)

    def _received_before(self, item: _Posted, content: VersionContent) -> list[StoredAttachment]:
        """The files of an earlier attempt, if it is recent and the notice is still the same."""
        draft = self._interrupted.get(item.id) or self._archive.incomplete_version(item.id)
        if draft is None or not self._is_recent(draft):
            return []
        same = text_hash(draft.content) == text_hash(content)
        return list(draft.content.attachments) if same else []

    def _is_recent(self, draft: VersionDraft | StoredVersion) -> bool:
        return self._clock.now() - draft.fetched_at < _RESUME_WITHIN

    def _keep_reserve(
        self, visit: _Visit, step: int = _STEP_REQUESTS, *, opening: bool = False
    ) -> None:
        """Start a step only if the restoration still fits after it, and let it end in time."""
        if self._finishing:
            raise DeadlineReached("the server is stopping")
        restoring = len(self._opened) + len(self._strays) + opening
        reserve = 2 * _LIST_REQUESTS + _LOGIN_REQUESTS + restoring if restoring else 0
        if available_at := self._pacer.available_at(reserve + step):
            raise HourlyLimitReached(available_at)
        visit.call.deadline = Deadline(visit.end.at - reserve * self._pace)
        if visit.call.deadline.remaining(self._clock) < step * self._pace:
            message = "there is not enough time left in this call"
            if not visit.opened:  # a call of its own is not enough either
                message += " (if that happens again and again, the portal is slow, and the"
                message += " Administrator should raise RESPONSE_TIME_SECONDS)"
            raise DeadlineReached(message)

    async def _receive(self, visit: _Visit, link: AttachmentLink) -> StoredAttachment:
        """Fetch and archive a file of the open notice.

        While archiving is stopped, a file is fetched only to compare it, if that was asked for.
        """
        file = _not_kept(link, AttachmentStatus.CAPACITY)
        stopped = self._archive.capacity().stopped
        if stopped and not visit.force:
            return file
        try:
            async with self._downloading(visit, link) as stream:
                if stopped:
                    copy = await self._archive.spool(file.id, stream)
                    received = StoredBlob(copy.sha256, copy.size, stream.media_type)
                else:
                    received = await self._archive.store_blob(stream)
        except AttachmentTooLarge:  # for a temporary copy
            return file
        if not isinstance(received, StoredBlob):
            return replace(file, status=received)
        return replace(
            file,
            media_type=_media_type(link.file_name, received.media_type),
            size=received.size,
            sha256=received.sha256,
            status=AttachmentStatus.CAPACITY if stopped else AttachmentStatus.ARCHIVED,
        )

    @asynccontextmanager
    async def _downloading(
        self, visit: _Visit, link: AttachmentLink
    ) -> AsyncGenerator[DownloadStream]:
        """Receive a file of the open notice, and tell apart why it does not arrive."""
        self._keep_reserve(visit)
        started = self._clock.monotonic()
        visit.received += 1
        try:
            async with self._board.download(link, visit.call) as stream:
                try:
                    yield stream
                except OSError:
                    self._write_failed = True
                    raise _NotStored("the server could not store the file") from None
        except PortalUnavailable:
            raise AttachmentFailed("the portal did not send the file") from None
        except DeadlineReached:
            # A file that had a call for itself would never arrive, and would block its notice.
            alone = visit.opened == visit.received == 1 and not self._finishing
            if alone and self._clock.monotonic() - started >= self._response_seconds / 3:
                raise AttachmentFailed("the file takes longer than one call may last") from None
            raise

    def _keep(
        self, wanted: _Wanted, item: _Posted, draft: VersionDraft, answer: _Answer
    ) -> ReturnedNotice:
        """Archive a fetched notice, and return it also if that is not possible."""
        record = item.record or self._settle(item, draft.content)
        latest = self._archive.version(record.id) if record else None
        change = Change.FIRST_FETCH
        if latest:
            pairs = same_files(latest.content, draft.content)
            change = Change.UPDATED if pairs is None else Change.UNCHANGED
            unknown = [(old, new) for old, new in pairs or () if old.sha256 and not new.sha256]
            if unknown:
                message = (
                    "these attachments could not be compared with the archived ones, so they may"
                    f" have changed: {', '.join(old.id for old, _ in unknown)}"
                )
                if any(new.status is not AttachmentStatus.TOO_LARGE for _, new in unknown):
                    message += "; repeat the call with force to try again"
                answer.fail(wanted.id, ErrorCode.ATTACHMENT_FAILED, message)
        stored = latest if change is Change.UNCHANGED else None
        if record:
            with self._writing():
                stored = self._archive.save_version(record.id, draft).version or stored
        self._interrupted.pop(item.id, None)
        notice_id = record.id if record else item.id
        earlier = self._unarchived.pop(notice_id, None)
        if record and stored:
            return self._returned(wanted.id, record, stored, Source.PORTAL, change)
        content = draft.content
        compared = any(file.sha256 for file in content.attachments)
        if earlier and not compared and same_content(earlier.content, content):
            content = earlier.content  # keeps the identifiers of its attachments
        self._unarchived[notice_id] = replace(draft, content=content)
        if len(self._unarchived) > _MAX_UNARCHIVED:
            del self._unarchived[next(iter(self._unarchived))]
        return ReturnedNotice(
            requested_id=wanted.id,
            id=notice_id,
            content=content,
            fetched_at=draft.fetched_at,
            confirmed_at=draft.fetched_at,
            source=Source.PORTAL,
            change=change,
            version=None,
            versions=tuple(self._archive.versions(notice_id)),
            posting_status=PostingStatus.POSTED,
        )

    def _settle(self, item: _Posted, content: VersionContent) -> CatalogRecord | None:
        """Decide by its content which notice an ambiguous entry is. In doubt it is a new one."""
        candidates = [
            record.id for record in self._archive.records() if record.list_key == item.place.key
        ]
        known = {each: self._last_content(each) for each in candidates}
        same = [each for each, last in known.items() if last and surely_same(last, content)]
        if not same and item.alone and list(known.values()) == [None]:
            same = candidates  # nothing was ever returned that this could contradict
        record = None
        with self._writing():
            notice_id = same[0] if same else None
            record = self._archive.settle(
                item.entry, notice_id, alone=item.alone, at=self._clock.now()
            )
        return record

    def _last_content(self, notice_id: str) -> VersionContent | None:
        last = self._archive.version(notice_id) or self._unarchived.get(notice_id)
        return last and last.content

    def _fall_back(self, wanted: _Wanted, error: NoticesError, answer: _Answer) -> None:
        """Return what is archived, if anything, together with the reason."""
        answer.fail_with(wanted.id, error)
        record = wanted.record and next(
            (each for each in self._archive.records() if each.id == wanted.id), None
        )  # the same call may have found out that it stood for another one
        stored = record and self._archived(wanted.id, record)
        if stored:
            answer.found[wanted.id] = stored

    # --- Attachments -------------------------------------------------------------------------

    async def get_attachment(self, query: AttachmentQuery) -> AttachmentResult:
        portal = PortalReport(PortalStatus.NOT_ACCESSED, self._last_complete_list())
        answer = _Answer()
        wanted = self._find_file(query.id)
        if wanted is None:
            message = "no attachment has this identifier now; get a valid one from get_notices"
            answer.fail(query.id, ErrorCode.UNKNOWN_ID, message)
        elif content := self._archive.open_content(query.id):
            version = self._archive.version_of(query.id)
            if content.received_at or version is None:  # a temporary copy
                source, at = Source.PORTAL, content.received_at or wanted.draft.fetched_at
            else:
                source, at = Source.ARCHIVE, version.confirmed_at
            answer.attachment = _returned_file(wanted.file, content, source, at)
        else:
            portal = await _result_of(self._start(self._fetch_file(wanted, answer)))
        return AttachmentResult(portal, answer.attachment, tuple(answer.failures))

    def _find_file(self, attachment_id: str) -> _File | None:
        drafts = dict(self._unarchived)
        if version := self._archive.version_of(attachment_id):
            draft = VersionDraft(version.content, version.body_html, True, version.fetched_at)
            drafts = {version.notice_id: draft}
        for notice_id, draft in drafts.items():
            files = draft.content.attachments
            for index, file in enumerate(files):
                if file.id == attachment_id:
                    position = sum(_looks_like(file, other) for other in files[:index])
                    notices = self._identify([notice_id], _Answer())
                    return _File(file, position, notices[0], draft) if notices else None
        return None

    async def _fetch_file(self, wanted: _File, answer: _Answer) -> PortalReport:
        async def fetch(visit: _Visit) -> None:
            try:
                try:
                    answer.attachment = await self._fetch_file_once(visit, wanted)
                except SessionExpired:
                    await self._renew_list(visit)
                    answer.attachment = await self._fetch_file_once(visit, wanted)
            except NoticesError as error:
                answer.fail_with(wanted.file.id, error)

        try:
            portal = await self._visit(answer, fetch)
        except NoticesError as error:  # there is no list
            answer.fail_with(wanted.file.id, error)
            portal = self._stale(error.code)
        answer.failures.extend(self._not_restored())
        return portal

    async def _fetch_file_once(self, visit: _Visit, wanted: _File) -> ReturnedAttachment:
        """Open the notice that has the file. Of like notices, its text and files tell which."""
        for item in visit.listing.possible(wanted.notice):
            detail = await self._open(visit, item, wanted.notice.id)
            links = [link for link in detail.attachments if _looks_like(wanted.file, link)]
            same_text = text_hash(_text_of(detail)) == text_hash(wanted.content)
            if same_text and len(links) > wanted.position:
                content = await self._archive_late(visit, wanted, links[wanted.position])
                if content is None:
                    async with self._downloading(visit, links[wanted.position]) as stream:
                        content = await self._archive.spool(wanted.file.id, stream)
                now = self._find_file(wanted.file.id) or wanted  # its type may be known better
                return _returned_file(now.file, content, Source.PORTAL, self._clock.now())
        raise AttachmentFailed(
            "the notice has changed since then; call get_notices with force and use the"
            " identifiers that it returns"
        )

    async def _archive_late(
        self, visit: _Visit, wanted: _File, link: AttachmentLink
    ) -> ContentHandle | None:
        """Archive a file that was skipped earlier, unless that is still impossible."""
        notice_id = wanted.notice.id
        latest = self._archive.version(notice_id)
        if (
            wanted.notice.record is None
            or wanted.file.status is AttachmentStatus.TOO_LARGE
            or self._archive.capacity().stopped
            or not (notice_id in self._unarchived or (latest and latest.content == wanted.content))
        ):
            return None
        try:
            received = await self._receive(visit, link)
        except _NotStored:
            return None
        if received.status is not AttachmentStatus.ARCHIVED:
            return None
        files = [
            replace(received, id=file.id) if file.id == wanted.file.id else file
            for file in wanted.content.attachments
        ]
        with self._writing():
            # The other files of a version that is archived already were not compared now.
            at = self._clock.now()
            if latest and latest.content == wanted.content:
                at = latest.confirmed_at
            draft = replace(_with_files(wanted.draft, files), fetched_at=at)
            if self._archive.save_version(notice_id, draft).version:
                self._unarchived.pop(notice_id, None)
        return self._archive.open_content(wanted.file.id)

    # --- Alerts ------------------------------------------------------------------------------

    def alerts(self) -> list[Alert]:
        """Conditions that need somebody's attention, for every response."""
        alerts: list[Alert] = []
        if self._session.login_stopped():
            alerts.append(
                Alert(
                    AlertCode.LOGIN_STOPPED,
                    "The portal rejected the user ID or the password, so the server has stopped"
                    " logging in. Only archived notices are available.",
                    "Correct PORTAL_USER_ID or PORTAL_PASSWORD in .env or docker-compose.yml and"
                    " run `docker compose up -d`; a restart alone keeps the old values. If they"
                    " are right, run the command clear-login-stop instead.",
                )
            )
        capacity = self._archive.capacity()
        if capacity.stopped:
            usage, limit = (
                round(size / MEGABYTE) for size in (capacity.usage_bytes, capacity.limit_bytes)
            )
            cause = "The archive has reached its limit"
            action = "Raise ARCHIVE_LIMIT_MB, provide the space for it, and restart the server."
            if not capacity.limit_reached:
                cause = "The disk of the archive has no free space"
                action = "Free space on the disk of the archive, or move the archive."
            alerts.append(
                Alert(
                    AlertCode.ARCHIVE_CAPACITY,
                    f"{cause}; it uses {usage} of {limit} MB. New notices are returned but not"
                    " archived. Nothing that is archived is deleted.",
                    action,
                )
            )
        if self._write_failed:
            alerts.append(
                Alert(
                    AlertCode.ARCHIVE_WRITE_FAILED,
                    "Something could not be written to the archive and is not kept.",
                    "Check that the volume of the archive is writable and healthy.",
                )
            )
        if self._session.survey_reminder_seen:
            alerts.append(
                Alert(
                    AlertCode.SURVEY_REMINDER,
                    "Unanswered surveys wait on the portal. Tell the Student about them.",
                    "None. The Student answers the surveys on the portal.",
                )
            )
        return alerts

    # --- Unread state ------------------------------------------------------------------------

    def _note_opening(self, item: _Posted, reported_as: str) -> None:
        """Remember that a notice was unread, so that it becomes so again even after a crash."""
        self._remember(item.id, self._opened.get(item.id) or _Opened(reported_as, item.place))

    def _remember(self, notice_id: str, opened: _Opened) -> None:
        self._opened[notice_id] = opened
        with self._writing():
            self._archive.journal_add(notice_id, *opened.place)

    def _forget(self, notice_id: str) -> None:
        del self._opened[notice_id]
        self._tried.discard(notice_id)
        with self._writing():
            self._archive.journal_remove(notice_id)

    async def _restore_at_startup(self) -> None:
        call = self._new_call()
        with suppress(NoticesError):  # the next call tries again
            async with self._pacer.lane(call.deadline):
                await self._restore(call)

    async def _first_list(self, call: CallContext) -> _Listing:
        """The list that a call starts from."""
        if self._finishing:  # while the call was waiting for its turn
            raise DeadlineReached("the server is stopping")
        earlier, self._write_failed = self._write_failed, False
        try:
            return await self._read_list(call)
        except NoticesError:
            self._write_failed |= earlier  # nothing shows that writing works again
            raise

    async def _restore_opened(self, visit: _Visit) -> None:
        visit.call.deadline = visit.end
        visit.listing = await self._restore_open_ones(visit.call) or visit.listing

    async def _restore_open_ones(
        self, call: CallContext, listing: _Listing | None = None
    ) -> _Listing | None:
        """Return the newest list. What fails is named in the answer, and tried by the next call."""
        if self._opened or self._strays:
            try:
                return await self._restore(call, listing)
            except NoticesError:
                pass
            except Exception as error:  # the answer is still of use
                _logger.error("restoration failed: %s", type(error).__name__)
        return None

    async def _restore(self, call: CallContext, listing: _Listing | None = None) -> _Listing:
        try:
            return await self._try_to_restore(call, listing or await self._read_list(call))
        except SessionExpired:  # a second time in the same call it is SessionFailed
            return await self._try_to_restore(call, await self._read_list(call))

    async def _try_to_restore(self, call: CallContext, listing: _Listing) -> _Listing:
        """Make the opened notices unread again. The list that comes last has to confirm it."""
        changed = renewed = False
        restored: dict[str, _Opened] = {}
        try:
            # One that failed before comes last, so that it cannot keep the others from their turn.
            for notice_id in sorted(self._opened, key=self._tried.__contains__):
                opened = self._opened[notice_id]
                for item in self._still_read(opened, listing) or ():
                    self._tried.add(notice_id)
                    try:
                        # It was unread before it was opened, whatever the list says now.
                        await self._board.restore_unread(replace(item.entry, unread=True), call)
                    except PortalUnavailable:  # perhaps only for this one
                        if renewed:
                            raise
                        listing = await self._read_list(call)
                        changed, renewed = False, True
                        continue
                    except UnreadNotRestored:
                        changed = True
                        continue
                    changed = True
                    # The portal has shown it as unread. If it is read later, that was the Student.
                    self._forget(notice_id)
                    restored[notice_id] = opened
            if changed:
                listing = await self._read_list(call)
            for notice_id, opened in restored.items():
                if self._still_read(opened, listing):
                    self._remember(notice_id, opened)
                    self._tried.add(notice_id)
            for notice_id, opened in list(self._opened.items()):
                left = self._still_read(opened, listing)
                if left or (left is None and not listing.complete):
                    continue
                if left is None:
                    self._given_up.append(opened.reported_as)
                self._forget(notice_id)
            return listing
        finally:  # it may also end with the time or the session
            if restored.keys() - self._opened.keys():
                self._restoring_fails = False
            elif len(self._tried) > 1:  # something can be wrong with a single one alone
                self._restoring_fails = True

    @staticmethod
    def _still_read(opened: _Opened, listing: _Listing) -> list[_Posted] | None:
        """The entries that must become unread for an opened notice, or None if that is unclear."""
        like = [item for item in listing.posted if item.place.key == opened.place.key]
        read = [item for item in like if not item.entry.unread]
        if any(item.place == opened.place for item in like):
            return [item for item in read if item.place == opened.place]
        # Like notices came or went, so its place no longer tells which one it is, and the Student
        # may have read the others.
        return [] if listing.complete and not read else None

    def _not_restored(self) -> tuple[Failure, ...]:
        """Report the notices that may be marked as read by mistake."""
        if self._pacer.in_use:
            return ()  # they are open, and the call that uses the portal takes care of them
        may_be_read = "the portal may show this notice as read although the Student has not read it"
        repeated = "the next call that uses the portal tries again to mark it as unread"
        given_up = (
            "this can also concern another notice that was opened instead; they cannot be told"
            " apart, for example because of the same title, so nothing was changed"
        )
        waiting = [each.reported_as for each in (*self._opened.values(), *self._strays)]
        reports = {notice_id: repeated for notice_id in waiting}
        reports |= {notice_id: given_up for notice_id in self._given_up}
        self._given_up.clear()
        return tuple(
            Failure(notice_id, ErrorCode.UNREAD_NOT_RESTORED, f"{may_be_read}; {rest}")
            for notice_id, rest in reports.items()
        )

    # --- Portal ------------------------------------------------------------------------------

    async def _visit(
        self, answer: _Answer, work: Callable[[_Visit], Awaitable[None]], *, force: bool = False
    ) -> PortalReport:
        """Do the work of a call between a fresh list and the restoration of unread notices.

        Raises only if there is no list; `work` puts its own failures into the answer.
        """
        call = self._new_call()
        self._check_hourly_limit()
        async with self._pacer.lane(call.deadline):
            visit = _Visit(call, call.deadline, await self._first_list(call), answer, force)
            try:
                await work(visit)
            except Exception:
                await self._restore_opened(visit)
                raise
            await self._restore_opened(visit)
        portal = self._report(visit.listing)
        return replace(portal, available_at=answer.available_at or portal.available_at)

    def _new_call(self) -> CallContext:
        return CallContext(Deadline.after(self._response_seconds, self._clock))

    def _check_hourly_limit(self) -> None:
        """Fail at once, instead of waiting for a turn that would be of no use."""
        if available_at := self._pacer.available_at():
            raise HourlyLimitReached(available_at)

    async def _read_list(self, call: CallContext) -> _Listing:
        """Fetch the list, find out which notices it shows, and update the catalog."""
        started, allowed = self._clock.monotonic(), self._pacer.remaining()
        try:
            found = await self._board.fetch_list(call)
        except SessionExpired:  # a second time in the same call it is SessionFailed
            found = await self._board.fetch_list(call)
        average = (self._clock.monotonic() - started) / max(1, allowed - self._pacer.remaining())
        self._pace = max(average, self._pacer.request_interval)
        at = self._clock.now()
        matches = match(found.entries, self._archive.records(), complete=found.complete)
        records = [each.record if isinstance(each, Certain) else None for each in matches]
        with self._writing():
            records = self._archive.apply_list(matches, complete=found.complete, at=at)
        places = _places(found.entries)
        if found.complete:
            kept = self._provisional.keys() & set(places)
            self._provisional = {place: self._provisional[place] for place in kept}
        posted: list[_Posted] = []
        for place, entry, record in zip(places, found.entries, records, strict=True):
            known = record or self._provisional.setdefault(
                place, _Provisional(f"p-{secrets.token_hex(6)}", at)
            )
            alone = found.complete and place.total == 1
            posted.append(_Posted(known.id, place, alone, entry, record, known.first_seen_at))
        listing = _Listing(tuple(posted), found.complete, at)
        for stray in self._strays:
            self._identify_stray(stray, listing)
        self._strays.clear()
        return listing

    def _identify_stray(self, stray: _Stray, listing: _Listing) -> None:
        """Find out which notice was opened by mistake, or report that nobody can tell."""
        like = [item for item in listing.posted if item.entry.title == stray.title]
        before = {place.key for place in stray.places}
        new = [item for item in like if item.place.key not in before]
        for item in new:
            if not item.entry.unread:
                self._note_opening(item, item.id)
        if not new and (not like or stray.places != frozenset(item.place for item in like)):
            self._given_up.append(stray.reported_as)

    def _report(self, listing: _Listing) -> PortalReport:
        """Describe an answer that is based on a list from this call."""
        if not listing.complete:
            return self._stale(ErrorCode.PORTAL_UNAVAILABLE)
        return PortalReport(
            PortalStatus.CURRENT, listing.checked_at, available_at=self._pacer.available_at()
        )

    def _stale(self, reason: ErrorCode) -> PortalReport:
        return PortalReport(
            PortalStatus.STALE, self._last_complete_list(), reason, self._pacer.available_at()
        )

    def _last_complete_list(self) -> datetime | None:
        stored = self._archive.get(LAST_COMPLETE_LIST)
        return datetime.fromisoformat(stored) if stored else None

    # --- Helpers -----------------------------------------------------------------------------

    def _start[T](self, work: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        """Run work in a task of the server, so that the end of a request does not stop it."""
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._finished)
        return task

    def _finished(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        # Asking for the exception keeps asyncio from logging it with its message.
        if not task.cancelled() and (error := task.exception()):
            _logger.error("portal work failed: %s", type(error).__name__)

    @contextmanager
    def _writing(self) -> Generator[None]:
        """Go on without the archive if it cannot be written, and remember that for an alert."""
        try:
            yield
        except ArchiveError:
            self._write_failed = True


async def _result_of[T](task: asyncio.Task[T]) -> T:
    """Wait for a task without cancelling it when the waiting call is cancelled."""
    await asyncio.wait([task])
    return task.result()


def _places(entries: Sequence[ListEntry]) -> list[_Place]:
    keys = [list_key(entry) for entry in entries]
    counts, seen = Counter(keys), Counter[str]()
    places: list[_Place] = []
    for key in keys:
        places.append(_Place(key, seen[key], counts[key]))
        seen[key] += 1
    return places


def _listed(item: _Posted) -> ListedNotice:
    if item.record:
        # The catalog is outdated if it could not be written.
        return replace(
            _known(item.record), unread=item.entry.unread, attention=item.entry.attention
        )
    return ListedNotice(
        id=item.id,
        title=item.entry.title,
        posted_on=item.entry.posted_on,
        unread=item.entry.unread,
        attention=item.entry.attention,
        first_seen_at=item.first_seen_at,
        posting_status=PostingStatus.POSTED,
        archived=False,
        content_fetched_at=None,
    )


def _known(record: CatalogRecord) -> ListedNotice:
    return ListedNotice(
        id=record.id,
        title=record.title,
        posted_on=record.posted_on,
        unread=record.unread,
        attention=record.attention,
        first_seen_at=record.first_seen_at,
        posting_status=record.posting_status,
        archived=record.latest_version is not None,
        content_fetched_at=record.content_fetched_at,
    )


def _matches(notice: ListedNotice, query: ListQuery) -> bool:
    return (
        (not query.title_contains or _folded(query.title_contains) in _folded(notice.title))
        and (not query.unread_only or notice.unread is True)
        and query.posting in ("all", notice.posting_status)
    )


def _folded(text: str) -> str:
    """Ignore case and the width of characters when searching."""
    return unicodedata.normalize("NFKC", text).casefold()


def _part(key: str, snapshot: _Snapshot, offset: int) -> ListResult:
    end = offset + snapshot.limit
    total = len(snapshot.notices)
    return ListResult(
        portal=snapshot.portal,
        notices=snapshot.notices[offset:end],
        total=total,
        cursor=f"{key}.{offset}",
        next_cursor=f"{key}.{end}" if end < total else None,
        failures=snapshot.failures,
    )


def _with_files(draft: VersionDraft, files: Sequence[StoredAttachment]) -> VersionDraft:
    return replace(draft, content=replace(draft.content, attachments=tuple(files)))


def _take(known: list[StoredAttachment], link: AttachmentLink) -> StoredAttachment | None:
    """Take a file out of those that are known already."""
    for position, file in enumerate(known):
        if _looks_like(file, link):
            return known.pop(position)
    return None


def _looks_like(file: StoredAttachment, other: StoredAttachment | AttachmentLink) -> bool:
    return (file.file_name, file.displayed_size) == (other.file_name, other.displayed_size)


def _text_of(detail: NoticeDetail) -> VersionContent:
    """The content of an open notice without its files."""
    return VersionContent(
        title=detail.title,
        body_text=detail.body_text,
        sender=detail.sender,
        category=detail.category,
        period=detail.period,
        attachments=(),
    )


def _not_kept(link: AttachmentLink, status: AttachmentStatus) -> StoredAttachment:
    return StoredAttachment(
        id=new_attachment_id(),
        file_name=link.file_name,
        media_type=_media_type(link.file_name),
        size=None,
        displayed_size=link.displayed_size,
        sha256=None,
        status=status,
    )


def _returned_file(
    file: StoredAttachment, content: ContentHandle, source: Source, confirmed_at: datetime
) -> ReturnedAttachment:
    return ReturnedAttachment(
        file.id, file.file_name, file.media_type, content, source, confirmed_at
    )


def _media_type(file_name: str, announced: str | None = None) -> str:
    """What the portal announces, or else what the name suggests."""
    unknown = "application/octet-stream"
    if announced and announced != unknown:
        return announced
    return mimetypes.guess_type(file_name)[0] or unknown
