"""The login to the portal, and every request that is sent to it."""

import asyncio
import hashlib
import hmac
import logging
import secrets
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Self
from urllib.parse import urljoin

import httpx2
from pydantic import SecretStr

from notices_mcp.models import (
    CallContext,
    Clock,
    CredentialsRejected,
    DeadlineReached,
    LoginStopped,
    PortalUnavailable,
    SessionExpired,
    SessionFailed,
    StateStore,
)
from notices_mcp.pacer import Pacer
from notices_mcp.pages import (
    PASSWORD_FIELD,
    USER_ID_FIELD,
    FormState,
    PageKind,
    apply_partial,
    classify,
    form_state,
    is_partial,
    login_form,
    menu_id,
    partial_redirect,
    reminder_confirmation,
    requested_transition,
)

_MAX_REDIRECTS = 5
_MAX_REMINDERS = 3
_PAGE_TYPES = ("text/html", "text/xml", "application/xhtml+xml")
_PARTIAL_HEADERS = {
    "Accept": "application/xml, text/xml, */*; q=0.01",
    "Faces-Request": "partial/ajax",
    "X-Requested-With": "XMLHttpRequest",
}
_REQUEST_TIMEOUT = 30.0
_LOGIN_PAUSE = 300.0
_LOGIN_STOP_KEY = "login_stop"
_SURVEY_REMINDER_KEY = "survey_reminder"
_SESSION_FAILED = "the session still looks expired after a new login"

_logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PortalPage:
    """A page that is opened from the main menu. Without a label it is the top page."""

    menu_label: str | None


TOP_PAGE = PortalPage(menu_label=None)


@dataclass(frozen=True, slots=True)
class DownloadRequest:
    form: str
    fields: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class DownloadStream:
    size: int | None
    media_type: str
    _response: httpx2.Response = field(repr=False)

    def chunks(self) -> AsyncIterator[bytes]:
        return self._response.aiter_bytes(64 * 1024)


def clear_login_stop(store: StateStore) -> bool:
    """Allow logins again after the Administrator has dealt with a rejection.

    Tells whether they were stopped.
    """
    if store.get(_LOGIN_STOP_KEY) is None:
        return False
    store.set(_LOGIN_STOP_KEY, None)
    return True


class PortalSession:
    """Keeps one login and reuses it. Calls must hold the pacer's lane.

    The portal remembers which page is open, so requests build on each other: `submit` and
    `download` act on the page that the previous request returned.
    """

    def __init__(
        self,
        *,
        base_url: str,
        user_id: SecretStr,
        password: SecretStr,
        pacer: Pacer,
        store: StateStore,
        clock: Clock,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url
        self._user_id = user_id
        self._password = password
        self._pacer = pacer
        self._store = store
        self._clock = clock
        # Whether the portal asked for surveys at the last login
        self.survey_reminder_seen = store.get(_SURVEY_REMINDER_KEY) is not None
        self._page: FormState | None = None
        self._requests_sent = 0
        self._next_login_at = 0.0
        self._stop_not_stored = False
        self._checked_stop: tuple[str, bool] | None = None
        self._receiving: asyncio.Timeout | None = None  # ends the download that is running
        self._downloads_stopped = False
        self._client = httpx2.AsyncClient(
            transport=transport,
            headers={"User-Agent": "notices-mcp"},
            timeout=_REQUEST_TIMEOUT,
            follow_redirects=False,
            trust_env=False,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._client.aclose()

    async def open_page(self, page: PortalPage, call: CallContext) -> str:
        """Open a page, and log in first if that is necessary."""
        while True:
            if call.session_failed:
                raise SessionFailed(_SESSION_FAILED)
            if self._page is None:
                await self._log_in(call)
            try:
                return await self._navigate(page, call)
            except SessionExpired:
                continue  # a second expiry in the same call raises SessionFailed instead

    async def submit(self, form: str, fields: Mapping[str, str], call: CallContext) -> str:
        """Send a form of the open page and return the page that follows."""
        page = self._open_page_or_expired()
        html = await self._fetch("POST", page.action, {**page.fields, form: form, **fields}, call)
        self._check_page(html, call)
        self._page = form_state(html)
        return html

    async def update(self, html: str, fields: Mapping[str, str], call: CallContext) -> str:
        """Send what a script of the open page sends, and return the page with the changes.

        Some buttons have an effect only in this form. `html` is the open page.
        """
        page = self._open_page_or_expired()
        sent = {**page.fields, **fields, "javax.faces.partial.ajax": "true"}
        answer = await self._fetch("POST", page.action, sent, call, _PARTIAL_HEADERS)
        if is_partial(answer):
            target = partial_redirect(answer)
            if target is None:
                answer = apply_partial(html, answer)
            else:
                answer = await self._fetch("GET", target, None, call)
        self._check_page(answer, call)
        self._page = form_state(answer)
        return answer

    @asynccontextmanager
    async def download(
        self, request: DownloadRequest, call: CallContext
    ) -> AsyncGenerator[DownloadStream]:
        """Receive a file. The open page stays the same, unless the portal sends a page instead."""
        if self._downloads_stopped:
            raise DeadlineReached("the server is stopping")
        page = self._open_page_or_expired()
        fields = {**page.fields, request.form: request.form, **request.fields}
        try:
            async with (
                asyncio.timeout(None) as self._receiving,
                self._request("POST", page.action, fields, call) as response,
            ):
                media_type = response.headers.get("content-type", "").partition(";")[0].strip()
                if media_type in _PAGE_TYPES and "content-disposition" not in response.headers:
                    await response.aread()
                    self._check_page(response.text, call)
                    self._page = form_state(response.text)  # the portal has moved on to this page
                    raise PortalUnavailable("the portal sent a page instead of a file")
                length = response.headers.get("content-length", "")
                encoded = "content-encoding" in response.headers
                size = int(length) if length.isdecimal() and not encoded else None
                yield DownloadStream(size, media_type or "application/octet-stream", response)
        except TimeoutError:  # from `stop_downloads`
            self._page = None
            raise DeadlineReached("the server is stopping") from None
        finally:
            self._receiving = None

    def stop_downloads(self) -> None:
        """Cut off the running download and refuse others. Everything else goes on."""
        if self._receiving and not self._downloads_stopped:
            self._receiving.reschedule(asyncio.get_running_loop().time())
        self._downloads_stopped = True

    def login_stopped(self) -> bool:
        """Whether the portal has rejected these credentials and nobody has cleared the stop."""
        if self._stop_not_stored:
            return True
        stored = self._store.get(_LOGIN_STOP_KEY)
        if stored is None:
            return False
        if self._checked_stop is None or self._checked_stop[0] != stored:
            salt = bytes.fromhex(stored.partition(":")[0])
            same = hmac.compare_digest(self._fingerprint(salt), stored)
            self._checked_stop = (stored, same)
        return self._checked_stop[1]

    # --- Login and navigation --------------------------------------------------------------

    async def _log_in(self, call: CallContext) -> None:
        if self.login_stopped():
            raise LoginStopped("logins are stopped because the portal rejected the credentials")
        if self._clock.monotonic() < self._next_login_at:
            raise PortalUnavailable("logins are paused because the last one had no clear result")
        self._client.cookies.clear()
        html = await self._fetch("GET", self._base_url, None, call)
        if classify(html, after_login=False) is not PageKind.LOGIN:
            raise PortalUnavailable("the portal does not show its login page")
        form = login_form(html)
        credentials = {
            USER_ID_FIELD: self._user_id.get_secret_value(),
            PASSWORD_FIELD: self._password.get_secret_value(),
        }
        sent_before = self._requests_sent
        rejected = False
        try:
            html = await self._fetch("POST", form.action, {**form.fields, **credentials}, call)
            match classify(html, after_login=True):
                case PageKind.PORTAL:
                    self._page = form_state(html)
                    self._note_reminder(seen=False)
                case PageKind.LOGIN_REJECTED:
                    rejected = True
                    self._stop_logins()
                    raise CredentialsRejected("the portal rejected the user ID or the password")
                case _:
                    raise PortalUnavailable("the portal did not complete the login")
        finally:
            # Repeating a login without knowing why it failed could lock the account.
            unclear = self._page is None and not rejected
            if unclear and self._requests_sent > sent_before:
                self._next_login_at = self._clock.monotonic() + _LOGIN_PAUSE

    def _stop_logins(self) -> None:
        try:
            self._store.set(_LOGIN_STOP_KEY, self._fingerprint(secrets.token_bytes(16)))
        except Exception as error:  # the stop still holds until a restart
            self._stop_not_stored = True
            _logger.error("login stop not stored: %s", type(error).__name__)

    def _fingerprint(self, salt: bytes) -> str:
        """Identify the credentials without revealing them, to notice when they change."""
        user_id = self._user_id.get_secret_value().encode()
        password = self._password.get_secret_value().encode()
        both = len(user_id).to_bytes(4) + user_id + password
        digest = hashlib.scrypt(both, salt=salt, n=2**15, r=8, p=1, maxmem=2**26)
        return f"{salt.hex()}:{digest.hex()}"

    async def _navigate(self, page: PortalPage, call: CallContext) -> str:
        # The menu is always used from the top page.
        html = await self.submit(
            "headerForm", {"rx.sync.source": "headerForm:logo", "headerForm:logo": ""}, call
        )
        html = await self._pass_reminders(html, call)
        if page.menu_label is None:
            return html
        fields = {
            "menuForm:mainMenu": "menuForm:mainMenu",
            "rx.sync.source": "menuForm:mainMenu",
            "menuForm:mainMenu_menuid": menu_id(html, page.menu_label),
        }
        return await self.submit("menuForm", fields, call)

    async def _pass_reminders(self, html: str, call: CallContext) -> str:
        """Confirm the reminder of unanswered surveys, which blocks the menu after a login."""
        for _ in range(_MAX_REMINDERS):
            confirmation = reminder_confirmation(html)
            if confirmation is None:
                return html
            self._note_reminder(seen=True)
            html = await self.submit("funcForm", confirmation, call)
            # The portal answers with the same page and a script that opens the next one.
            transition = requested_transition(html)
            if transition is not None:
                html = await self.submit("headerForm", transition, call)
        if reminder_confirmation(html) is not None:
            raise PortalUnavailable("the portal keeps showing its reminder of surveys")
        return html

    def _note_reminder(self, *, seen: bool) -> None:
        if seen == self.survey_reminder_seen:
            return
        self.survey_reminder_seen = seen
        try:
            self._store.set(_SURVEY_REMINDER_KEY, "seen" if seen else None)
        except Exception as error:  # it is still known until a restart
            _logger.warning("survey reminder not stored: %s", type(error).__name__)

    def _open_page_or_expired(self) -> FormState:
        if self._page is None:
            raise SessionExpired("no portal page is open")
        return self._page

    def _check_page(self, html: str, call: CallContext) -> None:
        kind = classify(html, after_login=False)
        if kind is PageKind.PORTAL:
            return
        self._page = None
        if kind not in (PageKind.LOGIN, PageKind.EXPIRED):
            raise PortalUnavailable("the portal sent an unknown page")
        if call.relogin_used:
            call.session_failed = True
            raise SessionFailed(_SESSION_FAILED)
        call.relogin_used = True
        raise SessionExpired("the portal session has expired")

    # --- HTTP ------------------------------------------------------------------------------

    async def _fetch(
        self,
        method: str,
        address: str,
        fields: Mapping[str, str] | None,
        call: CallContext,
        headers: Mapping[str, str] | None = None,
    ) -> str:
        async with self._request(method, address, fields, call, headers) as response:
            await response.aread()
            return response.text

    @asynccontextmanager
    async def _request(
        self,
        method: str,
        address: str,
        fields: Mapping[str, str] | None,
        call: CallContext,
        headers: Mapping[str, str] | None = None,
    ) -> AsyncGenerator[httpx2.Response]:
        """Send a request, follow redirects within the portal, and hide details of failures.

        Every request takes its own turn at the pacer, redirects included.
        """
        url = self._portal_url(self._base_url, address)
        try:
            for _ in range(_MAX_REDIRECTS + 1):
                await self._pacer.request_slot(call.deadline)
                self._requests_sent += 1
                async with asyncio.timeout(call.deadline.remaining(self._clock)):
                    async with self._client.stream(
                        method, url, data=fields, headers=headers
                    ) as response:
                        if not response.has_redirect_location:
                            if response.is_error:
                                raise PortalUnavailable("the portal answered with an error status")
                            yield response
                            return
                        if method != "GET" and response.status_code in (307, 308):
                            raise PortalUnavailable("the portal asked to send a form elsewhere")
                        url = self._portal_url(url, response.headers["location"])
                        method, fields, headers = "GET", None, None
            raise PortalUnavailable("the portal redirects endlessly")
        except TimeoutError:
            self._page = None
            raise DeadlineReached("the portal did not answer within the response time") from None
        except httpx2.HTTPError, httpx2.InvalidURL:
            self._page = None
            raise PortalUnavailable("the connection to the portal failed") from None

    def _portal_url(self, base: str, address: str) -> str:
        """Resolve an address, and refuse everything outside the portal's own origin."""
        try:
            target = httpx2.URL(urljoin(base, address))
        except httpx2.InvalidURL, ValueError:
            raise PortalUnavailable("the portal sent an invalid address") from None
        portal = httpx2.URL(self._base_url)
        if (target.scheme, target.host, target.port) != (portal.scheme, portal.host, portal.port):
            raise PortalUnavailable("the portal pointed to an address outside itself")
        return str(target)
