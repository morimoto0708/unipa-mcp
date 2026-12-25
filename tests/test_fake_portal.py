"""The fake portal must behave like a portal, or the tests that rely on it prove nothing."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from urllib.parse import urljoin

import httpx2
import pytest
from fake_portal import (
    BASE_URL,
    NEXT_NOTICE,
    PASSWORD,
    USER_ID,
    FakeNotice,
    FakePortal,
)

from notices_mcp.pages import (
    PASSWORD_FIELD,
    USER_ID_FIELD,
    PageKind,
    apply_partial,
    attachments,
    browser_fields,
    classify,
    form_state,
    login_form,
    menu_id,
    open_all_tab,
    parse_detail,
    parse_list,
    show_all,
    show_files,
)

type Browser = httpx2.AsyncClient


def browse(portal: FakePortal, scenario: Callable[[Browser], Awaitable[None]]) -> None:
    async def run() -> None:
        async with httpx2.AsyncClient(transport=portal.transport()) as browser:
            await scenario(browser)

    asyncio.run(run())


async def log_in(browser: Browser, password: str = PASSWORD) -> str:
    form = login_form((await browser.get(BASE_URL)).text)
    fields = {**form.fields, USER_ID_FIELD: USER_ID, PASSWORD_FIELD: password}
    return (await browser.post(urljoin(BASE_URL, form.action), data=fields)).text


async def submit(browser: Browser, page: str, fields: dict[str, str]) -> str:
    state = form_state(page)
    return (
        await browser.post(urljoin(BASE_URL, state.action), data={**state.fields, **fields})
    ).text


async def open_notices(browser: Browser) -> str:
    top = await log_in(browser)
    return await submit(browser, top, {"menuForm:mainMenu_menuid": menu_id(top, "掲示板")})


def test_a_login_leads_to_the_portal_and_every_request_is_recorded() -> None:
    portal = FakePortal()

    async def scenario(browser: Browser) -> None:
        assert classify(await log_in(browser), after_login=True) is PageKind.PORTAL

    browse(portal, scenario)
    assert [request.method for request in portal.requests] == ["GET", "POST"]
    assert portal.login_attempts == 1


def test_wrong_credentials_are_rejected_with_a_message() -> None:
    async def scenario(browser: Browser) -> None:
        page = await log_in(browser, "wrong")
        assert classify(page, after_login=True) is PageKind.LOGIN_REJECTED

    browse(FakePortal(), scenario)


def test_tokens_change_and_an_outdated_token_is_refused() -> None:
    async def scenario(browser: Browser) -> None:
        old = await log_in(browser)
        new = await submit(browser, old, {"headerForm:logo": ""})
        assert classify(new, after_login=False) is PageKind.PORTAL
        assert form_state(new).fields["rx-token"] != form_state(old).fields["rx-token"]
        refused = await submit(browser, old, {"headerForm:logo": ""})
        assert classify(refused, after_login=False) is PageKind.LOGIN

    browse(FakePortal(), scenario)


def test_an_expired_session_and_maintenance() -> None:
    portal = FakePortal()

    async def scenario(browser: Browser) -> None:
        top = await log_in(browser)
        portal.expire_session()
        assert classify(await submit(browser, top, {}), after_login=False) is PageKind.EXPIRED
        portal.maintenance = True
        page = (await browser.get(BASE_URL)).text
        assert classify(page, after_login=False) is PageKind.UNKNOWN

    browse(portal, scenario)


def test_a_redirect_can_be_injected_once() -> None:
    portal = FakePortal()
    portal.redirect_next_to = "https://elsewhere.example/"

    async def scenario(browser: Browser) -> None:
        first = await browser.get(BASE_URL)
        assert (first.status_code, first.headers["location"]) == (302, "https://elsewhere.example/")
        assert (await browser.get(BASE_URL)).status_code == 200

    browse(portal, scenario)


def test_opening_a_notice_marks_it_as_read_and_the_toggle_restores_it() -> None:
    portal = FakePortal([FakeNotice("題名A", unread=True), FakeNotice("題名B", unread=True)])

    async def scenario(browser: Browser) -> None:
        page = await open_notices(browser)
        assert "題名A" in page
        detail = await submit(browser, page, {"funcForm:open:1": "funcForm:open:1"})
        assert portal.notices[1].body in detail
        assert [notice.unread for notice in portal.notices] == [True, False]
        await submit(browser, detail, {"funcForm:unread:1": "on"})
        assert [notice.unread for notice in portal.notices] == [True, True]

    browse(portal, scenario)


def test_a_file_that_was_not_prepared_is_answered_with_a_page() -> None:
    portal = FakePortal([FakeNotice("題名", attachments={"資料.pdf": b"%PDF-"})])

    async def scenario(browser: Browser) -> None:
        page = await open_notices(browser)
        detail = await submit(browser, page, {"funcForm:open:0": ""})
        answer = await submit(browser, detail, {"pkx02201:ch:appendList:0:j_idt532": ""})
        assert classify(answer, after_login=False) is PageKind.PORTAL

    browse(portal, scenario)


async def script(browser: Browser, page: str, fields: Mapping[str, str]) -> str:
    """Send a partial request, as the scripts of the portal do."""
    state = form_state(page)
    answer = await browser.post(
        urljoin(BASE_URL, state.action),
        data={**state.fields, **fields},
        headers={"faces-request": "partial/ajax"},
    )
    return apply_partial(page, answer.text)


def test_a_notice_becomes_read_by_opening_and_unread_again_by_the_toggle() -> None:
    portal = FakePortal([FakeNotice("a", unread=False), FakeNotice("b", flagged=True)])

    async def scenario(browser: Browser) -> None:
        page = await open_notices(browser)
        entry = parse_list(page).entries[1]
        fields = {**browser_fields(page, "funcForm"), **entry.open_fields}
        page = await script(browser, page, fields)
        assert parse_detail(page).title == "b"
        assert [notice.unread for notice in portal.notices] == [False, False]
        page = await open_notices(browser)
        entry = parse_list(page).entries[1]
        assert not entry.unread
        fields = {**browser_fields(page, "funcForm"), **entry.unread_fields}
        page = await script(browser, page, fields)
        assert [notice.unread for notice in portal.notices] == [False, True]
        assert [entry.unread for entry in parse_list(page).entries] == [False, True]

    browse(portal, scenario)
    assert [notice.flagged for notice in portal.notices] == [False, True]


def test_a_wrong_button_or_a_missing_checkbox_does_harm() -> None:
    portal = FakePortal([FakeNotice(name, flagged=True) for name in "ab" * 8])

    async def scenario(browser: Browser) -> None:
        page = await open_notices(browser)
        page = await script(browser, page, parse_list(page).entries[0].open_fields)
        page = await script(browser, page, {"javax.faces.source": NEXT_NOTICE})
        assert parse_detail(page).title == "b"
        assert not portal.notices[1].unread
        page = await open_notices(browser)
        page = await script(browser, page, open_all_tab(page))
        flag = "funcForm:flag:3_input"
        fields = {name: value for name, value in (show_all(page) or {}).items() if name != flag}
        await script(browser, page, fields)
        assert [n for n, notice in enumerate(portal.notices) if not notice.flagged] == [3]

    browse(portal, scenario)


def test_notices_can_change_at_any_time_and_any_request_can_be_interrupted() -> None:
    a, b = FakeNotice("a", attachments={"x": b"1"}), FakeNotice("b")
    portal = FakePortal([a, b])

    async def scenario(browser: Browser) -> None:
        page = await open_notices(browser)
        page = await script(browser, page, parse_list(page).entries[0].open_fields)
        portal.notices[:] = [b, FakeNotice("c"), a]
        page = await script(browser, page, show_files(page) or {})
        assert [link.file_name for link in attachments(page)] == ["x"]  # still those of a
        page = await open_notices(browser)
        assert [entry.title for entry in parse_list(page).entries] == ["b", "c", "a"]

        def interrupt(request: httpx2.Request) -> None:
            if b"open%3A1" in request.content:
                raise httpx2.ReadTimeout("marker")

        portal.before_answer = interrupt
        with pytest.raises(httpx2.ReadTimeout):
            await script(browser, page, parse_list(page).entries[1].open_fields)
        page = await script(browser, page, parse_list(page).entries[2].open_fields)
        page = await script(browser, page, show_files(page) or {})
        assert parse_detail(page).title == "a"

    browse(portal, scenario)
