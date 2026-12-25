import asyncio
import logging
from collections.abc import Awaitable, Callable

import httpx2
import pytest
from fake_portal import (
    BASE_URL,
    PASSWORD,
    REMINDER_BUTTON,
    USER_ID,
    FakeNotice,
    FakePortal,
)
from pydantic import SecretStr
from support import FakeClock, MemoryStateStore

from notices_mcp.models import (
    CallContext,
    CredentialsRejected,
    Deadline,
    DeadlineReached,
    HourlyLimitReached,
    NoticesError,
    PageStructureError,
    PortalUnavailable,
    SessionExpired,
    SessionFailed,
)
from notices_mcp.pacer import Pacer
from notices_mcp.pages import (
    ALL_TAB,
    ListTab,
    PageKind,
    classify,
    list_tabs,
    open_all_tab,
    show_all,
)
from notices_mcp.session import TOP_PAGE, DownloadRequest, PortalPage, PortalSession

NOTICES = PortalPage(menu_label="掲示板")


class Bench:
    """A session in front of the fake portal, with a clock that never really waits."""

    def __init__(
        self,
        portal: FakePortal | None = None,
        store: MemoryStateStore | None = None,
        clock: FakeClock | None = None,
        password: str = PASSWORD,
        per_hour: int = 200,
    ) -> None:
        self.portal = portal or FakePortal(
            [FakeNotice("marker-title", attachments={"a": b"x" * 9})]
        )
        self.store = store or MemoryStateStore()
        self.clock = clock or FakeClock()
        self.pacer = Pacer(
            self.store, self.clock, call_interval=10, request_interval=1, requests_per_hour=per_hour
        )
        self.session = PortalSession(
            base_url=BASE_URL,
            user_id=SecretStr(USER_ID),
            password=SecretStr(password),
            pacer=self.pacer,
            store=self.store,
            clock=self.clock,
            transport=self.portal.transport(),
        )

    def call(self, seconds: float = 60) -> CallContext:
        return CallContext(Deadline.after(seconds, self.clock))


def run(bench: Bench, scenario: Callable[[Bench], Awaitable[None]]) -> None:
    async def main() -> None:
        async with bench.session:
            await scenario(bench)

    asyncio.run(main())


def test_the_first_call_logs_in_and_later_calls_reuse_the_session() -> None:
    async def scenario(bench: Bench) -> None:
        for _ in range(3):
            html = await bench.session.open_page(NOTICES, bench.call())
            assert "marker-title" in html

    bench = Bench()
    run(bench, scenario)
    assert bench.portal.login_attempts == 1


def test_an_expired_session_is_renewed_once_within_the_same_call() -> None:
    async def scenario(bench: Bench) -> None:
        await bench.session.open_page(TOP_PAGE, bench.call())
        bench.portal.expire_session()
        assert "marker-title" in await bench.session.open_page(NOTICES, bench.call())

    bench = Bench()
    run(bench, scenario)
    assert bench.portal.login_attempts == 2


def test_a_session_that_never_works_stops_after_one_new_login() -> None:
    async def scenario(bench: Bench) -> None:
        with pytest.raises(SessionFailed):
            await bench.session.open_page(NOTICES, bench.call())

    bench = Bench()
    bench.portal.sessions_never_work = True
    run(bench, scenario)
    assert bench.portal.login_attempts == 2


def test_an_expiry_during_submit_is_left_to_the_caller_and_uses_up_the_new_login() -> None:
    async def scenario(bench: Bench) -> None:
        call = bench.call()
        await bench.session.open_page(NOTICES, call)
        bench.portal.expire_session()
        with pytest.raises(SessionExpired):
            await bench.session.submit("funcForm", {"funcForm:open:0": ""}, call)
        await bench.session.open_page(NOTICES, call)
        bench.portal.expire_session()
        with pytest.raises(SessionFailed):
            await bench.session.submit("funcForm", {"funcForm:open:0": ""}, call)

    bench = Bench()
    run(bench, scenario)
    assert bench.portal.login_attempts == 2


def test_submit_needs_an_open_page() -> None:
    async def scenario(bench: Bench) -> None:
        with pytest.raises(SessionExpired):
            await bench.session.submit("funcForm", {}, bench.call())

    bench = Bench()
    run(bench, scenario)
    assert bench.portal.requests == []


def test_submit_sends_the_newest_tokens() -> None:
    async def scenario(bench: Bench) -> None:
        call = bench.call()
        await bench.session.open_page(NOTICES, call)
        for _ in range(2):
            html = await bench.session.submit("funcForm", {"funcForm:open:0": ""}, call)
            assert classify(html, after_login=False) is PageKind.PORTAL

    bench = Bench()
    run(bench, scenario)
    assert bench.portal.requests[-1].fields["funcForm"] == "funcForm"


def test_every_request_is_counted_including_login_and_redirects() -> None:
    async def scenario(bench: Bench) -> None:
        bench.portal.redirect_next_to = BASE_URL
        await bench.session.open_page(NOTICES, bench.call())

    bench = Bench()
    run(bench, scenario)
    assert len(bench.portal.requests) > 4
    assert 200 - bench.pacer.remaining() == len(bench.portal.requests)
    assert bench.clock.elapsed == len(bench.portal.requests) - 1


@pytest.mark.parametrize(
    "target",
    [
        "https://elsewhere.example/uprx/",
        "http://portal.example/uprx/",
        "https://portal.example:8443/uprx/",
        "//elsewhere.example/",
    ],
)
def test_redirects_outside_the_portal_are_refused(target: str) -> None:
    async def scenario(bench: Bench) -> None:
        bench.portal.redirect_next_to = target
        with pytest.raises(PortalUnavailable):
            await bench.session.open_page(TOP_PAGE, bench.call())

    bench = Bench()
    run(bench, scenario)
    assert len(bench.portal.requests) == 1


def test_a_login_form_that_points_outside_the_portal_gets_no_credentials() -> None:
    sent: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(
            200,
            html="""<form id="loginForm" action="https://elsewhere.example/">
            <input name="loginForm:userId"><input name="loginForm:password"></form>""",
        )

    class Hijacked(FakePortal):
        def transport(self) -> httpx2.MockTransport:
            return httpx2.MockTransport(handler)

    async def scenario(bench: Bench) -> None:
        with pytest.raises(PortalUnavailable):
            await bench.session.open_page(TOP_PAGE, bench.call())

    run(Bench(Hijacked()), scenario)
    assert [request.method for request in sent] == ["GET"]


def test_endless_redirects_end() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(302, headers={"location": BASE_URL})

    class Looping(FakePortal):
        def transport(self) -> httpx2.MockTransport:
            return httpx2.MockTransport(handler)

    async def scenario(bench: Bench) -> None:
        with pytest.raises(PortalUnavailable):
            await bench.session.open_page(TOP_PAGE, bench.call())

    run(Bench(Looping()), scenario)


@pytest.mark.parametrize("problem", ["maintenance", "unknown page", "network"])
def test_an_unavailable_portal_is_not_a_rejection(problem: str) -> None:
    async def scenario(bench: Bench) -> None:
        bench.portal.maintenance = problem == "maintenance"
        bench.portal.unknown_page_after_login = problem == "unknown page"
        if problem == "network":
            bench.portal.fail_next_with = httpx2.ConnectError(f"cannot reach {BASE_URL}")
        with pytest.raises(PortalUnavailable) as caught:
            await bench.session.open_page(TOP_PAGE, bench.call())
        assert "portal.example" not in str(caught.value)
        assert caught.value.__context__ is None or caught.value.__suppress_context__

    run(Bench(), scenario)


def test_rejected_credentials_are_reported_as_such() -> None:
    async def scenario(bench: Bench) -> None:
        with pytest.raises(CredentialsRejected):
            await bench.session.open_page(TOP_PAGE, bench.call())

    run(Bench(password="wrong"), scenario)


def test_an_unknown_menu_label_is_an_unexpected_structure() -> None:
    async def scenario(bench: Bench) -> None:
        with pytest.raises(PageStructureError):
            await bench.session.open_page(PortalPage(menu_label="ない"), bench.call())

    run(Bench(), scenario)


@pytest.mark.parametrize("reminders", [1, 2])
def test_survey_reminders_after_login_are_confirmed_and_remembered(reminders: int) -> None:
    async def scenario(bench: Bench) -> None:
        assert not bench.session.survey_reminder_seen
        html = await bench.session.open_page(NOTICES, bench.call())
        assert "marker-title" in html
        await bench.session.open_page(NOTICES, bench.call())
        assert bench.session.survey_reminder_seen
        confirmed = [r for r in bench.portal.requests if REMINDER_BUTTON in r.fields]
        assert len(confirmed) == reminders

        bench.portal.survey_reminders = 0
        bench.portal.expire_session()
        await bench.session.open_page(NOTICES, bench.call())
        assert not bench.session.survey_reminder_seen

    bench = Bench()
    bench.portal.survey_reminders = reminders
    run(bench, scenario)


def test_a_reminder_that_never_ends_is_not_confirmed_forever() -> None:
    async def scenario(bench: Bench) -> None:
        with pytest.raises(PortalUnavailable):
            await bench.session.open_page(NOTICES, bench.call())
        assert len([r for r in bench.portal.requests if REMINDER_BUTTON in r.fields]) == 3

    bench = Bench()
    bench.portal.survey_reminders = 99
    run(bench, scenario)


def test_a_page_that_differs_from_the_known_reminder_is_left_alone() -> None:
    async def scenario(bench: Bench) -> None:
        with pytest.raises(PageStructureError):
            await bench.session.open_page(NOTICES, bench.call())
        assert not [r for r in bench.portal.requests if REMINDER_BUTTON in r.fields]

    bench = Bench()
    bench.portal.survey_reminders = 1
    bench.portal.reminder_extra = '<input type="radio" name="funcForm:answer">'
    run(bench, scenario)


def test_an_update_returns_the_page_with_its_changes_and_keeps_the_tokens_current() -> None:
    async def scenario(bench: Bench) -> None:
        call = bench.call()
        html = await bench.session.open_page(NOTICES, call)
        html = await bench.session.update(html, open_all_tab(html), call)
        fields = show_all(html)
        assert fields is not None
        html = await bench.session.update(html, fields, call)
        assert list_tabs(html)[ALL_TAB] == ListTab(shown=20, total=20)
        assert all(notice.unread for notice in bench.portal.notices)
        assert "marker-body" in await bench.session.submit(
            "funcForm", {"funcForm:open:0": ""}, call
        )
        assert bench.portal.login_attempts == 1

    run(Bench(FakePortal([FakeNotice(f"n{number}") for number in range(20)])), scenario)


def test_an_update_that_leads_to_the_login_page_is_an_expiry() -> None:
    async def scenario(bench: Bench) -> None:
        call = bench.call()
        html = await bench.session.open_page(NOTICES, call)
        bench.portal.partial_redirect = "/uprx/up/login.xhtml"
        with pytest.raises(SessionExpired):
            await bench.session.update(html, show_all(html) or {}, call)
        html = await bench.session.open_page(NOTICES, call)
        bench.portal.partial_redirect = "https://elsewhere.example/"
        with pytest.raises(PortalUnavailable):
            await bench.session.update(html, show_all(html) or {}, call)
        bench.portal.expire_session()
        with pytest.raises(SessionFailed):
            await bench.session.update(html, show_all(html) or {}, call)

    run(Bench(FakePortal([FakeNotice(f"n{number}") for number in range(20)])), scenario)


def test_limits_and_deadlines_stop_a_call_before_it_sends() -> None:
    async def scenario(bench: Bench) -> None:
        with pytest.raises(DeadlineReached):
            await bench.session.open_page(TOP_PAGE, bench.call(seconds=0.5))
        assert len(bench.portal.requests) == 1
        with pytest.raises(HourlyLimitReached):
            await bench.session.open_page(TOP_PAGE, bench.call())

    bench = Bench(per_hour=3)
    run(bench, scenario)
    assert len(bench.portal.requests) == 3


def test_a_download_is_streamed_with_its_size() -> None:
    async def scenario(bench: Bench) -> None:
        call = bench.call()
        await bench.session.open_page(NOTICES, call)
        html = await bench.session.submit("funcForm", {"funcForm:open:0": ""}, call)
        row = "pkx02201:ch:appendList:0"
        prepare = {"pkx02201:ch": "pkx02201:ch", "javax.faces.source": f"{row}:j_idt531"}
        await bench.session.update(html, prepare, call)
        request = DownloadRequest("pkx02201:ch", {f"{row}:j_idt532": ""})
        async with bench.session.download(request, call) as stream:
            assert stream.size == 9
            assert b"".join([chunk async for chunk in stream.chunks()]) == b"x" * 9
        await bench.session.submit("funcForm", {"funcForm:open:0": ""}, call)

    run(Bench(), scenario)


@pytest.mark.parametrize("media_type", ["text/html", "text/xml", "application/xhtml+xml"])
def test_a_page_instead_of_a_file_is_an_expiry_or_a_failure(media_type: str) -> None:
    async def scenario(bench: Bench) -> None:
        call = bench.call()
        await bench.session.open_page(NOTICES, call)
        bench.portal.page_type = media_type
        with pytest.raises(PortalUnavailable):
            async with bench.session.download(DownloadRequest("funcForm", {}), call):
                pytest.fail("a page was taken for a file")
        await bench.session.open_page(NOTICES, call)
        bench.portal.expire_session()
        with pytest.raises(SessionExpired):
            async with bench.session.download(DownloadRequest("funcForm", {}), call):
                pytest.fail("a login page was taken for a file")

    run(Bench(), scenario)


def test_neither_errors_nor_logs_contain_secrets(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="notices_mcp")
    messages: list[str] = []

    async def scenario(bench: Bench) -> None:
        for prepare in ("ok", "never", "maintenance", "network"):
            bench.portal.sessions_never_work = prepare == "never"
            bench.portal.maintenance = prepare == "maintenance"
            if prepare == "network":
                bench.portal.fail_next_with = httpx2.ReadError("marker-detail")
            try:
                await bench.session.open_page(NOTICES, bench.call())
            except NoticesError as error:
                messages.append(str(error))

    run(Bench(), scenario)
    assert messages
    assert "marker" not in caplog.text + "".join(messages)
    assert "marker" not in repr(Bench().session)
