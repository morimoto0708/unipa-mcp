"""An in-memory portal for tests, used as an httpx2 transport.

Login and tokens follow the public login page and the reference implementation. The notice pages
are provisional: they follow the reference implementation only, until the structure of the real
pages is recorded. All texts are invented.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from html import escape
from urllib.parse import parse_qsl, quote

import httpx2

BASE_URL = "https://portal.example/uprx/"
USER_ID = "marker-user-id"
PASSWORD = "marker-password"

_LOGIN_PATH = "/uprx/up/login.xhtml"
_TOP_PATH = "/uprx/up/top.xhtml"
_NOTICES_PATH = "/uprx/up/notices.xhtml"
_NOTICES_MENU_ID = "2_0_1"
_REMINDER_PATH = "/uprx/up/reminder.xhtml"
REMINDER_BUTTON = "funcForm:j_idt167"
TRANSITION = "headerForm:j_idt109"


@dataclass
class FakeNotice:
    title: str
    body: str = "marker-body 本文"
    sender: str = "marker-sender"
    category: str = "お知らせ"
    unread: bool = True
    attention: bool = False
    attachments: dict[str, bytes] = field(default_factory=dict[str, bytes])


@dataclass(frozen=True)
class RecordedRequest:
    method: str
    url: httpx2.URL
    fields: Mapping[str, str]


@dataclass
class _Session:
    token: int
    path: str = _TOP_PATH
    reminders: int = 0
    confirmed: bool = False


class FakePortal:
    def __init__(self, notices: list[FakeNotice] | None = None) -> None:
        self.notices = notices or []
        self.password = PASSWORD
        self.maintenance = False
        self.sessions_never_work = False
        self.unknown_page_after_login = False
        self.survey_reminders = 0  # shown one after the other after each login
        self.reminder_extra = ""  # makes the reminder differ from the known one
        self.redirect_next_to: str | None = None
        self.fail_next_with: Exception | None = None
        self.before_answer: Callable[[httpx2.Request], None] | None = None
        self.requests: list[RecordedRequest] = []
        self.login_attempts = 0
        self._sessions: dict[str, _Session] = {}
        self._counter = 0

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self._handle)

    def expire_session(self) -> None:
        self._sessions.clear()

    # --- Routing ---------------------------------------------------------------------------

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        fields = dict(parse_qsl(request.content.decode(), keep_blank_values=True))
        self.requests.append(RecordedRequest(request.method, request.url, fields))
        if self.before_answer:
            self.before_answer(request)
        if self.fail_next_with:
            failure, self.fail_next_with = self.fail_next_with, None
            raise failure
        if self.redirect_next_to:
            target, self.redirect_next_to = self.redirect_next_to, None
            return httpx2.Response(302, headers={"location": target})
        if self.maintenance:
            return _page("<h1>ただいまメンテナンス中です</h1>")
        if request.url.path == _LOGIN_PATH and request.method == "POST":
            return self._log_in(fields)
        session = self._sessions.get(_cookie(request))
        if session is None or fields.get("rx-token") != str(session.token):
            return self._login_page()
        if request.method != "POST" or request.url.path != session.path:
            return self._login_page()
        return self._act(session, fields)

    def _log_in(self, fields: Mapping[str, str]) -> httpx2.Response:
        self.login_attempts += 1
        if self.unknown_page_after_login:
            return _page("<h1>お知らせ</h1>")
        given = (fields.get("loginForm:userId"), fields.get("loginForm:password"))
        if given != (USER_ID, self.password) or "javax.faces.ViewState" not in fields:
            return self._login_page("ログインIDまたはパスワードが正しくありません")
        name = f"marker-session-{self._next()}"
        session = _Session(token=self._next(), reminders=self.survey_reminders)
        if not self.sessions_never_work:
            self._sessions[name] = session
        response = self._top_page(session)
        response.headers["set-cookie"] = f"JSESSIONID={name}; Path=/uprx; Secure; HttpOnly"
        return response

    def _act(self, session: _Session, fields: Mapping[str, str]) -> httpx2.Response:
        if session.path == _REMINDER_PATH:
            if session.confirmed and {"headerForm", TRANSITION} <= fields.keys():
                session.reminders -= 1
                session.confirmed = False
                return self._top_page(session)
            # Everything else shows the reminder again. After the button it carries a script that
            # sends the next request, as the portal expects the browser to move on by itself.
            session.confirmed = {"funcForm", REMINDER_BUTTON} <= fields.keys()
            return self._top_page(session)
        if fields.get("menuForm:mainMenu_menuid") == _NOTICES_MENU_ID:
            session.path = _NOTICES_PATH
            return self._portal_page(session, self._notice_list())
        if "headerForm:logo" in fields:
            return self._top_page(session)
        for name in fields:
            match name.split(":"):
                case ["funcForm", "file", notice, position]:
                    return self._file(int(notice), int(position))
                case ["funcForm", "open", notice]:
                    self.notices[int(notice)].unread = False
                    return self._portal_page(session, self._detail(int(notice)))
                case ["funcForm", "unread", notice]:
                    opened = self.notices[int(notice)]
                    opened.unread = not opened.unread
                    return self._portal_page(session, self._notice_list())
                case _:
                    pass
        return self._top_page(session)

    # --- Pages -----------------------------------------------------------------------------

    def _login_page(self, message: str = "") -> httpx2.Response:
        error = f'<span class="ui-messages-error-detail">{message}</span>' if message else ""
        return _page(f"""{error}
<form id="loginForm" name="loginForm" method="post" action="{_LOGIN_PATH}">
<input type="hidden" name="loginForm" value="loginForm">
<input type="text" name="loginForm:userId"><input type="password" name="loginForm:password">
<button type="submit" name="loginForm:loginButton">ログイン</button>
<input type="hidden" name="javax.faces.ViewState" value="login-{self._next()}"></form>""")

    def _top_page(self, session: _Session) -> httpx2.Response:
        if session.reminders:
            session.path = _REMINDER_PATH
            content = survey_reminder(self.reminder_extra) + transition_script(session.confirmed)
            return self._portal_page(session, content, menu=False)
        session.path = _TOP_PATH
        return self._portal_page(session, "<div id='portalCont'>marker-top</div>")

    def _portal_page(
        self, session: _Session, content: str, *, menu: bool = True
    ) -> httpx2.Response:
        session.token = self._next()
        item = f"""<form id="menuForm" method="post" action="{session.path}">
<a class="ui-menuitem-link"
 data-pfconfirmcommand="{{'menuForm:mainMenu_menuid':'{_NOTICES_MENU_ID}'}}"
><span class="ui-menuitem-text">掲示板</span></a></form>"""
        return _page(f"""
<form id="headerForm" method="post" action="{session.path}">
<input type="hidden" name="rx-token" value="{session.token}">
<input type="hidden" name="rx-loginKey" value="marker-login-key">
<input type="hidden" name="rx-deviceKbn" value="1">
<input type="hidden" name="rx-loginType" value="">
<input type="hidden" name="javax.faces.ViewState" value="view-{session.token}"></form>
<nav id="mainMenu">{item if menu else ""}</nav>
<form id="funcForm" method="post" action="{session.path}">{content}</form>""")

    def _notice_list(self) -> str:
        rows = "".join(self._row(number, notice) for number, notice in enumerate(self.notices))
        return f"""<div class="ui-tabs-panels"><div role="tabpanel"></div>
<div role="tabpanel"><div class="ui-scrollpanel">{rows}</div></div></div>"""

    @staticmethod
    def _row(number: int, notice: FakeNotice) -> str:
        attention = '<i class="iconColorAttention"></i>' if notice.attention else ""
        checked = "checked" if notice.unread else ""
        target = f"funcForm:open:{number}"
        return f"""<div class="alignRight">{attention}
<span class="inlineBlock"><div type="button"><input type="checkbox" id="funcForm:flag:{number}">
</div></span><span class="inlineBlock"><div type="button">
<input type="checkbox" id="funcForm:unread:{number}" {checked}></div></span>
<a id="{target}" onclick="PrimeFaces.ab({{s:&quot;{target}&quot;,p:&quot;{target}&quot;}});"
>{escape(notice.title)}</a></div>"""

    def _detail(self, number: int) -> str:
        notice = self.notices[number]
        files = "".join(
            f'<a id="funcForm:file:{number}:{position}">{escape(name)}</a>({len(content)}B)<br>'
            for position, (name, content) in enumerate(notice.attachments.items())
        )
        rows = {
            "件名": escape(notice.title),
            "差出人": escape(notice.sender),
            "カテゴリ": escape(notice.category),
            "掲示期間": "<span>2026/04/01 09:00</span><span>～</span><span>2026/04/30 17:00</span>",
            "本文": notice.body,
            "添付ファイル": files,
        }
        table = "".join(
            f"<tr><td>{label}</td><td>{value}</td></tr>" for label, value in rows.items()
        )
        return f'<div class="ui-outputpanel"><table class="singleTable">{table}</table></div>'

    def _file(self, notice: int, position: int) -> httpx2.Response:
        name, content = list(self.notices[notice].attachments.items())[position]
        return httpx2.Response(
            200,
            content=content,
            headers={
                "content-type": "application/octet-stream",
                "content-disposition": f"attachment; filename*=UTF-8''{quote(name)}",
            },
        )

    def _next(self) -> int:
        self._counter += 1
        return self._counter


def survey_reminder(extra: str = "") -> str:
    """The content of the page that asks to answer surveys, as recorded from the real portal."""
    return f"""<div id="funcHeader"><h2>EUC未回答メッセージ<img alt="">[Xup001]</h2></div>
<input type="hidden" name="funcForm" value="funcForm"><div>marker-survey</div>
<button type="submit" id="{REMINDER_BUTTON}" name="{REMINDER_BUTTON}"
 onclick="PrimeFaces.ab({{s:&quot;{REMINDER_BUTTON}&quot;}});return false;"
><span class="ui-button-text">確定</span></button>{extra}"""


def transition_script(called: bool) -> str:
    """Every page defines the transition; only some pages call it."""
    call = "autoTransition();" if called else ""
    return f"""<script>autoTransition = function() {{PrimeFaces.ab({{s:"{TRANSITION}",
f:"headerForm",p:"{TRANSITION}",u:"@all",d:2000,pa:arguments[0]}});}}</script>
<script>$(function(){{{call}$(function() {{other();}});}});</script>"""


def _page(content: str) -> httpx2.Response:
    return httpx2.Response(200, html=f"<!DOCTYPE html><html><body>{content}</body></html>")


def _cookie(request: httpx2.Request) -> str:
    cookies = dict(
        part.strip().split("=", 1) for part in request.headers.get("cookie", "").split(";") if part
    )
    return cookies.get("JSESSIONID", "")
