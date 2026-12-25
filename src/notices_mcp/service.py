"""Answers the tools from the archive and the portal."""

import asyncio
import logging
import secrets
import unicodedata
from collections import Counter
from collections.abc import Coroutine, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Any, Literal, NamedTuple

from notices_mcp.archive import LAST_COMPLETE_LIST, Archive, ArchiveError
from notices_mcp.board import NoticeBoard
from notices_mcp.matching import list_key, match
from notices_mcp.models import (
    CallContext,
    CatalogRecord,
    Certain,
    Change,
    Clock,
    CursorExpired,
    Deadline,
    ErrorCode,
    Failure,
    HourlyLimitReached,
    InvalidArguments,
    ListEntry,
    NoticesError,
    PostingStatus,
    SessionExpired,
    StoredVersion,
    VersionContent,
)
from notices_mcp.pacer import Pacer
from notices_mcp.session import PortalSession

_MAX_IDS = 10
_MAX_SNAPSHOTS = 8
_SNAPSHOT_SECONDS = 30 * 60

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
    next_cursor: str | None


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
    confirmed_at: datetime  # the last time that the portal showed the same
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


# --- What the service remembers ------------------------------------------------------------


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
    entry: ListEntry
    record: CatalogRecord | None
    first_seen_at: datetime


@dataclass(frozen=True, slots=True)
class _Listing:
    posted: tuple[_Posted, ...]
    complete: bool
    checked_at: datetime


@dataclass(frozen=True, slots=True)
class _Wanted:
    """A valid identifier of a request: of a notice in the catalog, or a provisional one."""

    id: str
    record: CatalogRecord | None
    place: _Place | None


@dataclass(frozen=True, slots=True)
class _Snapshot:
    """A list as it was returned first, so that its further parts fit to each other."""

    notices: tuple[ListedNotice, ...]
    portal: PortalReport
    limit: int
    expires_at: float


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
        self._list_check: asyncio.Task[tuple[_Listing | None, PortalReport]] | None = None
        self._snapshots: dict[str, _Snapshot] = {}  # oldest first
        self._provisional: dict[_Place, _Provisional] = {}
        self._write_failed = False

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
        listing, portal = await _result_of(self._list_check)
        snapshot = _Snapshot(
            notices=tuple(notice for notice in self._merged(listing) if _matches(notice, query)),
            portal=portal,
            limit=query.limit,
            expires_at=self._clock.monotonic() + _SNAPSHOT_SECONDS,
        )
        key = secrets.token_hex(6)
        if len(snapshot.notices) > snapshot.limit:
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

    async def _check_list(self) -> tuple[_Listing | None, PortalReport]:
        call = self._new_call()
        try:
            self._check_hourly_limit()
            async with self._pacer.lane(call.deadline):
                listing = await self._read_list(call)
        except NoticesError as error:
            return None, self._stale(error.code)
        return listing, self._report(listing)

    def _merged(self, listing: _Listing | None) -> list[ListedNotice]:
        """What the portal lists, and then what else is known, newest first."""
        posted = listing.posted if listing else ()
        shown = {item.id for item in posted}
        unidentified = {item.place.key for item in posted if item.record is None}
        others = [
            record
            for record in self._archive.records()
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
        found: dict[str, ReturnedNotice] = {}
        failures: list[Failure] = []
        for wanted in self._identify(ids, failures):
            stored = wanted.record and self._archived(wanted.id, wanted.record, query.version)
            if stored:
                found[wanted.id] = stored
            elif query.version is not None:
                message = "this version does not exist; `versions` of the notice lists all of them"
                failures.append(Failure(wanted.id, ErrorCode.INVALID_ARGUMENTS, message))
            else:
                message = "the notice is not archived"
                failures.append(Failure(wanted.id, ErrorCode.NOT_COMPLETED, message))
        portal = PortalReport(PortalStatus.NOT_ACCESSED, self._last_complete_list())
        notices = tuple(found[each] for each in ids if each in found)
        return NoticeResult(portal, notices, tuple(failures))

    def _identify(self, ids: Sequence[str], failures: list[Failure]) -> list[_Wanted]:
        records = {record.id: record for record in self._archive.records()}
        places = {known.id: place for place, known in self._provisional.items()}
        known: list[_Wanted] = []
        for each in ids:
            if each in records or each in places:
                known.append(_Wanted(each, records.get(each), places.get(each)))
            else:
                message = "no notice has this identifier now; get a valid one from list_notices"
                failures.append(Failure(each, ErrorCode.UNKNOWN_ID, message))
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
            posting_status=record.posting_status,
        )

    # --- Portal ------------------------------------------------------------------------------

    def _new_call(self) -> CallContext:
        return CallContext(Deadline.after(self._response_seconds, self._clock))

    def _check_hourly_limit(self) -> None:
        """Fail at once, instead of waiting for a turn that would be of no use."""
        if available_at := self._pacer.available_at():
            raise HourlyLimitReached(available_at)

    async def _read_list(self, call: CallContext) -> _Listing:
        """Fetch the list, find out which notices it shows, and update the catalog."""
        try:
            found = await self._board.fetch_list(call)
        except SessionExpired:  # a second time in the same call it is SessionFailed
            found = await self._board.fetch_list(call)
        at = self._clock.now()
        matches = match(found.entries, self._archive.records())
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
            posted.append(_Posted(known.id, place, entry, record, known.first_seen_at))
        return _Listing(tuple(posted), found.complete, at)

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
        else:
            self._write_failed = False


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
        return _known(item.record)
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
        next_cursor=f"{key}.{end}" if end < total else None,
    )
