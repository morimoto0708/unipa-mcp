"""Domain types, error codes, and small contracts. No I/O and no business rules."""

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
from typing import ClassVar, Protocol

JST = timezone(timedelta(hours=9), "JST")


# --- Codes ---------------------------------------------------------------------------------


class ErrorCode(StrEnum):
    INVALID_ARGUMENTS = "invalid_arguments"
    UNKNOWN_ID = "unknown_id"
    CURSOR_EXPIRED = "cursor_expired"
    PORTAL_UNAVAILABLE = "portal_unavailable"
    PORTAL_SESSION_FAILED = "portal_session_failed"
    LOGIN_STOPPED = "login_stopped"
    HOURLY_LIMIT = "hourly_limit"
    NOT_COMPLETED = "not_completed"
    NO_LONGER_POSTED = "no_longer_posted"
    IDENTITY_MISMATCH = "identity_mismatch"
    IDENTITY_UNCONFIRMED = "identity_unconfirmed"
    UNREAD_PROTECTED = "unread_protected"
    UNREAD_NOT_RESTORED = "unread_not_restored"
    INTERNAL_ERROR = "internal_error"
    ATTACHMENT_FAILED = "attachment_failed"
    ATTACHMENT_CHANGED = "attachment_changed"
    ATTACHMENT_TOO_LARGE_TO_RELAY = "attachment_too_large_to_relay"
    RESPONSE_TOO_LARGE = "response_too_large"


class AlertCode(StrEnum):
    LOGIN_STOPPED = "login_stopped"
    ARCHIVE_CAPACITY = "archive_capacity"
    ARCHIVE_WRITE_FAILED = "archive_write_failed"
    SURVEY_REMINDER = "survey_reminder"


class PostingStatus(StrEnum):
    POSTED = "posted"
    REMOVED = "removed"
    UNCONFIRMED = "unconfirmed"


class AttachmentStatus(StrEnum):
    ARCHIVED = "archived"
    TOO_LARGE = "too_large"
    CAPACITY = "capacity"
    FAILED = "failed"


class Change(StrEnum):
    """What a fetch found out, compared with the archived version."""

    FIRST_FETCH = "first_fetch"
    UNCHANGED = "unchanged"
    UPDATED = "updated"


# --- Messages of the server ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Alert:
    """A condition that the Administrator must handle."""

    code: AlertCode
    message: str
    administrator_action: str


@dataclass(frozen=True, slots=True)
class Failure:
    """Why one requested item is missing. Never contains portal text."""

    id: str
    code: ErrorCode
    message: str
    retry: bool = False


# --- Notices on the portal -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ListEntry:
    """One row of the portal's list. The form fields are valid only for the page they came from."""

    title: str
    category: str
    unread: bool
    attention: bool
    posted_on: date | None
    portal_id: str | None
    open_fields: Mapping[str, str]
    unread_fields: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class PortalList:
    entries: tuple[ListEntry, ...]
    complete: bool


@dataclass(frozen=True, slots=True)
class Period:
    """The posting period as the portal shows it."""

    start: str | None
    end: str | None


@dataclass(frozen=True, slots=True)
class AttachmentLink:
    file_name: str
    displayed_size: str | None
    prepare_fields: Mapping[str, str]  # sent first; without it the portal sends a page
    download_fields: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class NoticeDetail:
    title: str
    sender: str
    category: str
    period: Period
    body_html: str
    body_text: str
    attachments: tuple[AttachmentLink, ...]


# --- Archived notices ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CatalogRecord:
    id: str
    list_key: str
    title: str
    posted_on: date | None
    attention: bool
    unread: bool | None
    posting_status: PostingStatus
    first_seen_at: datetime
    last_seen_at: datetime
    latest_version: int | None
    content_fetched_at: datetime | None


@dataclass(frozen=True, slots=True)
class StoredAttachment:
    id: str
    file_name: str
    media_type: str
    size: int | None
    displayed_size: str | None
    sha256: str | None
    status: AttachmentStatus


@dataclass(frozen=True, slots=True)
class VersionContent:
    """The part of a notice that decides whether it was updated."""

    title: str
    body_text: str
    sender: str
    category: str
    period: Period
    attachments: tuple[StoredAttachment, ...]


@dataclass(frozen=True, slots=True)
class StoredVersion:
    notice_id: str
    number: int
    content: VersionContent
    body_html: str
    complete: bool
    fetched_at: datetime
    confirmed_at: datetime


@dataclass(frozen=True, slots=True)
class JournalEntry:
    """A notice that was opened while unread and is not yet confirmed as unread again."""

    notice_id: str
    list_key: str
    position: int  # among the entries of the list with this key
    total: int  # how many of them there were
    opened_at: datetime


# --- Matching results ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Certain:
    entry: ListEntry
    record: CatalogRecord


@dataclass(frozen=True, slots=True)
class Unseen:
    entry: ListEntry


@dataclass(frozen=True, slots=True)
class Ambiguous:
    entry: ListEntry
    candidates: tuple[CatalogRecord, ...]


type Match = Certain | Unseen | Ambiguous


# --- Time and calls ------------------------------------------------------------------------


class Clock(Protocol):
    def now(self) -> datetime:
        """Wall-clock time in JST."""
        ...

    def monotonic(self) -> float: ...

    async def sleep(self, seconds: float) -> None: ...


@dataclass(frozen=True, slots=True)
class Deadline:
    """A point on the clock's monotonic scale."""

    at: float

    @classmethod
    def after(cls, seconds: float, clock: Clock) -> Deadline:
        return cls(clock.monotonic() + seconds)

    def remaining(self, clock: Clock) -> float:
        return max(0.0, self.at - clock.monotonic())


@dataclass(slots=True)
class CallContext:
    """State of one tool call. Mutable on purpose: it remembers the single allowed re-login."""

    deadline: Deadline
    relogin_used: bool = False
    session_failed: bool = False  # nothing more may be sent


class StateStore(Protocol):
    """State that must survive a restart. Lets the portal layer stay unaware of the archive."""

    def get(self, key: str) -> str | None: ...

    def set(self, key: str, value: str | None) -> None:
        """Store a value; None removes the key."""
        ...

    def log_request(self, at: datetime) -> None: ...

    def requests_since(self, at: datetime) -> list[datetime]:
        """Times later than `at`, oldest first."""
        ...


class ByteStream(Protocol):
    """A file on its way. Lets the archive store downloads without knowing the portal."""

    @property
    def size(self) -> int | None: ...

    @property
    def media_type(self) -> str: ...

    def chunks(self) -> AsyncIterator[bytes]: ...


# --- Expected failures ---------------------------------------------------------------------


class NoticesError(Exception):
    """Base of all expected failures. Messages never contain secrets or portal text."""

    code: ClassVar[ErrorCode]


class InvalidArguments(NoticesError):
    """The whole call makes no sense. The message names the argument."""

    code = ErrorCode.INVALID_ARGUMENTS


class CursorExpired(NoticesError):
    code = ErrorCode.CURSOR_EXPIRED


class DeadlineReached(NoticesError):
    code = ErrorCode.NOT_COMPLETED


class HourlyLimitReached(NoticesError):
    code = ErrorCode.HOURLY_LIMIT

    def __init__(self, available_at: datetime) -> None:
        super().__init__("the hourly limit of portal requests is reached")
        self.available_at = available_at


class PortalUnavailable(NoticesError):
    code = ErrorCode.PORTAL_UNAVAILABLE


class PageStructureError(PortalUnavailable):
    """A page lacks something the parser relies on. `rule` names the expectation, not the text."""

    def __init__(self, rule: str) -> None:
        super().__init__(f"unexpected page structure: {rule}")
        self.rule = rule


class SessionExpired(NoticesError):
    """The page that a request depends on is gone. The caller starts again from a fresh page."""

    code = ErrorCode.PORTAL_SESSION_FAILED


class SessionFailed(NoticesError):
    """The session still looks expired after the one allowed re-login."""

    code = ErrorCode.PORTAL_SESSION_FAILED


class LoginStopped(NoticesError):
    code = ErrorCode.LOGIN_STOPPED


class CredentialsRejected(LoginStopped):
    """The portal has just refused the credentials."""


class AttachmentFailed(NoticesError):
    code = ErrorCode.ATTACHMENT_FAILED


class AttachmentTooLarge(NoticesError):
    """A file that is not archived does not fit into the space for temporary copies either."""

    code = ErrorCode.ATTACHMENT_TOO_LARGE_TO_RELAY


class NoLongerPosted(NoticesError):
    code = ErrorCode.NO_LONGER_POSTED


class IdentityMismatch(NoticesError):
    """The portal opened another notice, of which `affected` are the listed ones it could be."""

    code = ErrorCode.IDENTITY_MISMATCH

    def __init__(self, title: str, affected: tuple[ListEntry, ...]) -> None:
        super().__init__(
            "the portal opened another notice than the requested one; it may be marked as read"
        )
        self.title = title  # of the notice that was opened
        self.affected = affected


class IdentityUnconfirmed(NoticesError):
    code = ErrorCode.IDENTITY_UNCONFIRMED


class UnreadProtected(NoticesError):
    code = ErrorCode.UNREAD_PROTECTED


class UnreadNotRestored(NoticesError):
    code = ErrorCode.UNREAD_NOT_RESTORED
