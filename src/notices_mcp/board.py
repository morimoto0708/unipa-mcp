"""The few things the server does with notices on the portal."""

from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from enum import Enum

from notices_mcp.matching import list_key
from notices_mcp.models import (
    AttachmentLink,
    CallContext,
    IdentityMismatch,
    IdentityUnconfirmed,
    ListEntry,
    NoticeDetail,
    PageStructureError,
    PortalList,
    PortalUnavailable,
    SessionExpired,
    UnreadNotRestored,
    UnreadProtected,
)
from notices_mcp.pages import (
    FILES_FORM,
    attachments,
    browser_fields,
    may_start_on,
    open_all_tab,
    parse_detail,
    parse_list,
    show_all,
    show_files,
    without_notice,
)
from notices_mcp.session import DownloadRequest, DownloadStream, PortalPage, PortalSession

_NOTICE_PAGE = PortalPage(menu_label="掲示板")
_LIST_FORM = "funcForm"


class UnreadMode(Enum):
    """How notices stay unread. Opening marks them as read on every portal seen so far."""

    RESTORE = "restore"
    UNAVAILABLE = "unavailable"


class NoticeBoard:
    """Works on the list that was fetched last. Calls must hold the pacer's lane.

    Except for `restore_unread`, nothing here is meant to change the portal; `open` does so as a
    side effect, because the portal marks an opened notice as read.
    """

    def __init__(
        self, session: PortalSession, unread_mode: UnreadMode = UnreadMode.RESTORE
    ) -> None:
        self.unread_mode = unread_mode
        self._session = session
        self._html = ""  # the open page, always with the newest tokens
        self._listed: Sequence[ListEntry] = ()  # what the caller got from `fetch_list`
        self._current: Sequence[ListEntry] = ()  # what the open page shows
        self._outdated = False  # whether read states may differ from the open page
        self._files: Sequence[AttachmentLink] = ()  # of the open notice
        self._gone = False  # whether the portal has left the page that `_html` holds

    async def fetch_list(self, call: CallContext) -> PortalList:
        found = await self._load_list(call)
        self._listed = found.entries
        return found

    async def open(self, entry: ListEntry, call: CallContext) -> NoticeDetail:
        """Read a notice of the list. An unread one becomes read, also if this fails."""
        if entry.unread and self.unread_mode is UnreadMode.UNAVAILABLE:
            raise UnreadProtected("there is no way to keep the notice unread")
        self._check_page()
        target = self._locate(entry)
        self._outdated = True
        self._files = ()
        self._html = without_notice(self._html)
        await self._update({**browser_fields(self._html, _LIST_FORM), **target.open_fields}, call)
        if fields := show_files(self._html):
            await self._update(fields, call)
        detail = parse_detail(self._html)
        if detail.title != entry.title or not may_start_on(detail.period, entry.posted_on):
            raise IdentityMismatch(
                detail.title,
                tuple(
                    other for other in self._listed if other.unread and other.title == detail.title
                ),
            )
        self._files = detail.attachments
        return detail

    @asynccontextmanager
    async def download(
        self, item: AttachmentLink, call: CallContext
    ) -> AsyncGenerator[DownloadStream]:
        """Receive a file of the open notice. After a failure it must be opened again."""
        self._check_page()
        if item not in self._files:
            raise ValueError("the file does not belong to the open notice")
        position = self._files.index(item)
        try:
            # The links hold outdated tokens as soon as another file was prepared.
            await self._update(attachments(self._html)[position].prepare_fields, call)
            fields = attachments(self._html)[position].download_fields
            async with self._session.download(DownloadRequest(FILES_FORM, fields), call) as stream:
                yield stream
        except PortalUnavailable:
            self._gone = True
            raise

    async def restore_unread(self, entry: ListEntry, call: CallContext) -> None:
        """Mark a notice as unread again. `entry` tells its state from before it was opened."""
        if not entry.unread:
            raise ValueError("the notice was read before")
        if self._outdated:
            await self._load_list(call)
        try:
            target = self._locate(entry)
            if target.unread:
                return
            fields = {**browser_fields(self._html, _LIST_FORM), **target.unread_fields}
            await self._update(fields, call)
            self._current = parse_list(self._html).entries
            restored = self._locate(entry).unread
        except IdentityUnconfirmed, PageStructureError:
            restored = False
        if not restored:
            raise UnreadNotRestored("the portal does not show the notice as unread again")

    async def _load_list(self, call: CallContext) -> PortalList:
        self._current = self._files = ()  # if this fails, nothing of the old page may be used
        self._outdated = True
        self._html = await self._session.open_page(_NOTICE_PAGE, call)
        if show_all(self._html):  # its button has no effect before the tab was opened
            await self._update(open_all_tab(self._html), call)
            if fields := show_all(self._html):
                await self._update(fields, call)
        found = parse_list(self._html)
        self._current = found.entries
        self._outdated = self._gone = False
        return found

    def _check_page(self) -> None:
        if self._gone:
            raise SessionExpired("the portal has left the page of the notice")

    async def _update(self, fields: Mapping[str, str], call: CallContext) -> None:
        self._html = await self._session.update(self._html, fields, call)

    def _locate(self, entry: ListEntry) -> ListEntry:
        """Find a listed entry on the open page, which may be newer than the list.

        Like notices are told apart by their order, as long as their number stays the same.
        """
        key = list_key(entry)
        listed = [other.open_fields for other in self._listed if list_key(other) == key]
        if entry.open_fields not in listed:
            raise ValueError("the entry is not from the latest list")
        current = [other for other in self._current if list_key(other) == key]
        if len(current) != len(listed):
            raise IdentityUnconfirmed("the notice cannot be found again on the list")
        return current[listed.index(entry.open_fields)]
