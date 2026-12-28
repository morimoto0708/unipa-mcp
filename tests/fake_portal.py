"""An in-memory portal for tests, used as an httpx2 transport.

It follows the structure and behavior that `research.md` records from the real portal. All texts
are invented. Tests may change `notices` at any time; what a page refers to is then found by its
position, as nobody knows how the real portal treats an outdated list.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from html import escape
from mimetypes import guess_type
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
SHOW_ALL = "funcForm:tabArea:1:j_idt414"
_FIRST_ROWS = 15
_DETAIL_PANEL = "bsd00702:dialogPanel"
SHOW_FILES = "bsd00702:ch:j_idt514"
NEXT_NOTICE = "bsd00702:ch:j_idt470"
_FILES_PANEL = "pkx02201:dialogPanel"
_FILES_FORM = "pkx02201:ch"


@dataclass
class FakeNotice:
    title: str
    body: str = "marker-body 本文"
    sender: str = "marker-sender"
    category: str = "お知らせ"
    unread: bool = True
    posted_on: str = "2026/04/01"
    attention: bool = False
    flagged: bool = False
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
    all_shown: bool = False
    all_tab_opened: bool = False
    opened: FakeNotice | None = None
    prepared: str = ""


class FakePortal:
    def __init__(self, notices: list[FakeNotice] | None = None) -> None:
        self.notices = notices or []
        self.password = PASSWORD
        self.maintenance = False
        self.partial_redirect = ""
        self.opening_marks_as_read = True
        self.next_panels_missing = False  # answer the next opening without what it shows
        self.unread_toggle_works = True
        self.show_all_works = True
        self.page_type = "text/html"  # the real portal sometimes labels a page text/xml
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
        response = self._answer(request)
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers["content-type"] = f"{self.page_type};charset=UTF-8"
        return response

    def _answer(self, request: httpx2.Request) -> httpx2.Response:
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
        if session is None and _cookie(request):
            return expired_answer(partial=request.headers.get("faces-request") == "partial/ajax")
        if session is None or fields.get("rx-token") != str(session.token):
            return self._login_page()
        if request.method != "POST" or request.url.path != session.path:
            return self._login_page()
        partial = request.headers.get("faces-request") == "partial/ajax"
        used, session.token = session.token, self._next()
        response = self._act(session, fields, partial)
        if "content-disposition" in response.headers:
            session.token = used  # a file brings no new tokens
        return response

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

    def _act(self, session: _Session, fields: Mapping[str, str], partial: bool) -> httpx2.Response:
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
            session.all_shown = session.all_tab_opened = False
            return self._portal_page(session, self._notice_list(session))
        if SHOW_ALL in fields:
            for number, notice in enumerate(self.notices[:_FIRST_ROWS]):
                # A missing checkbox counts as switched off, as in any form.
                notice.unread = f"funcForm:unread:{number}_input" in fields
                notice.flagged = f"funcForm:flag:{number}_input" in fields
            if not partial:  # recorded: the portal redraws the page, but shows no more entries
                return self._portal_page(session, self._notice_list(session))
            session.all_shown = session.all_tab_opened and self.show_all_works
            return self._partial(session)
        if partial:
            return self._script_request(session, fields)
        if "headerForm:logo" in fields:
            return self._top_page(session)
        for name in fields:
            if name.endswith("_input"):
                continue
            match name.split(":"):
                case ["pkx02201", "ch", "appendList", position, "j_idt532"]:
                    # recorded: without the request before it, the portal answers with a page
                    if session.opened and session.prepared == position:
                        session.prepared = ""
                        return self._file(session.opened, int(position))
                    return self._portal_page(session, self._notice_list(session))
                case ["funcForm", "open", notice]:
                    self._open(session, int(notice))
                    return self._portal_page(session, self._detail(session))
                case ["funcForm", "unread", notice]:
                    opened = self.notices[int(notice)]
                    opened.unread = not opened.unread
                    return self._portal_page(session, self._notice_list(session))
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

    def _script_request(self, session: _Session, fields: Mapping[str, str]) -> httpx2.Response:
        event = fields.get("javax.faces.behavior.event")
        match fields.get("javax.faces.source", "").split(":"):
            case ["funcForm", "tabArea"] if event == "tabChange":
                session.all_tab_opened = fields.get("funcForm:tabArea_tabindex") == "1"
            case ["funcForm", "unread", number] if event == "change":
                if self.unread_toggle_works:
                    checked = f"funcForm:unread:{number}_input" in fields
                    self.notices[int(number)].unread = checked
            case ["funcForm", "open", number]:
                self._open(session, int(number))
                return self._partial(session, {_DETAIL_PANEL: self._detail})
            case ["bsd00702", "ch", _] if fields["javax.faces.source"] == NEXT_NOTICE:
                position = [notice is session.opened for notice in self.notices].index(True)
                self._open(session, position + 1)
                return self._partial(session, {_DETAIL_PANEL: self._detail})
            case ["bsd00702", "ch", _] if SHOW_FILES in fields and "bsd00702:ch" in fields:
                return self._partial(session, {_FILES_PANEL: self._files})
            case ["pkx02201", "ch", "appendList", position, "j_idt531"] if _FILES_FORM in fields:
                session.prepared = position
                return self._partial(session, {})
            case _:
                pass
        return self._partial(session)

    def _open(self, session: _Session, number: int) -> None:
        session.opened = self.notices[number]
        if self.opening_marks_as_read:
            session.opened.unread = False

    def _partial(
        self,
        session: _Session,
        panels: Mapping[str, Callable[[_Session], str]] | None = None,
    ) -> httpx2.Response:
        """Answer a script: the panels that changed, by default the list, and the new tokens."""
        if panels is not None and self.next_panels_missing:
            self.next_panels_missing, panels = False, {}
        if self.partial_redirect:
            changes = f'<redirect url="{self.partial_redirect}"></redirect>'
        else:
            form = f"""<form id="funcForm" method="post" action="{session.path}">
{self._notice_list(session)}</form>"""
            parts = {
                target: f'<div id="{target}">{panel(session)}</div>'
                for target, panel in (panels or {}).items()
            }
            updates = "".join(
                f'<update id="{target}"><![CDATA[{content}]]></update>'
                for target, content in {
                    "headerForm:j_id16": _token(session),
                    **({"funcForm": form} if panels is None else parts),
                }.items()
            )
            view_state = f"<![CDATA[view-{session.token}]]>"
            changes = f"""<changes>{updates}
<update id="j_id1:javax.faces.ViewState:0">{view_state}</update></changes>"""
        text = f"""<?xml version='1.0' encoding='UTF-8'?>
<partial-response>{changes}</partial-response>"""
        return httpx2.Response(200, text=text, headers={"content-type": "text/xml"})

    def _portal_page(
        self, session: _Session, content: str, *, menu: bool = True
    ) -> httpx2.Response:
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
<form id="funcForm" method="post" action="{session.path}">{content}</form>
<div id="bsd00702:dialog"><span>掲示内容</span><div id="{_DETAIL_PANEL}"></div></div>
<div id="pkx02201:dialog"><span>添付</span><div id="{_FILES_PANEL}"></div></div>""")

    def _notice_list(self, session: _Session) -> str:
        """The list as recorded from the real portal, with three of its tabs."""
        shown = self.notices if session.all_shown else self.notices[:_FIRST_ROWS]
        rows = "".join(self._row(number, notice) for number, notice in enumerate(shown))
        more = f"""<button type="submit" id="{SHOW_ALL}" name="{SHOW_ALL}"
 onclick="PrimeFaces.ab({{s:&quot;{SHOW_ALL}&quot;,u:&quot;funcForm&quot;}});return false;"
><span class="ui-button-text">すべて表示する</span></button>"""
        if len(shown) == len(self.notices):
            more = ""
        unread = sum(notice.unread for notice in self.notices)
        everything = f"""<div class="ui-scrollpanel">{rows}</div>
<div class="keijiKensu">全{len(self.notices)}件{more}</div>"""
        return f"""<input type="hidden" name="funcForm" value="funcForm">{_token(session)}
<input type="text" name="funcForm:keyword">
<div class="ui-tabs" id="funcForm:tabArea"><ul>
<li><a>グループ</a></li><li><a>全表示</a></li><li><a>未読</a></li><li><a>申込</a></li></ul>
<div class="ui-tabs-panels"><div role="tabpanel"></div>
<div role="tabpanel" id="funcForm:tabArea:1:j_idt227">{everything}</div>
<div role="tabpanel"><div class="keijiKensu">全{unread}件</div></div>
<div role="tabpanel"></div></div>
<input type="hidden" name="funcForm:tabArea_activeIndex" value="0"></div>"""

    @staticmethod
    def _row(number: int, notice: FakeNotice) -> str:
        hidden = "" if notice.attention else "hiddenStyle"
        checked, label = ("checked", "既読にする") if notice.unread else ("", "未読にする")
        flagged = "checked" if notice.flagged else ""
        target = f"funcForm:open:{number}"
        return f"""<div class="alignRight"><dl class="keiji" id="keiji">
<i class="iconColorAttention {hidden}"></i><span class="keijiCategory">{notice.category}</span>
<a class="ui-commandlink" id="{target}" href="#"
 onclick="PrimeFaces.ab({{s:&quot;{target}&quot;,p:&quot;{target}&quot;}});return false;"
>{escape(notice.title)}</a> {notice.posted_on}</dl>
<span class="inlineBlock"><div type="button"><input type="checkbox" {flagged}
 id="funcForm:flag:{number}_input" name="funcForm:flag:{number}_input">
<span class="ui-button-text">フラグをつける</span></div>
<div type="button"><input type="checkbox" {checked}
 id="funcForm:unread:{number}_input" name="funcForm:unread:{number}_input">
<span class="ui-button-text">{label}</span></div></span></div>"""

    @staticmethod
    def _detail(session: _Session) -> str:
        """The open notice: a form of its own inside the dialog."""
        notice = session.opened or FakeNotice("")
        rows = {
            "差出人": escape(notice.sender),
            "カテゴリ": escape(notice.category),
            "件名": escape(notice.title),
            "本文": f'<div class="fr-box fr-view">{notice.body}</div>',
            "掲示期間": f"<span>{notice.posted_on}(水) 09:00</span><span class='fromto'>～</span>"
            "<span>2026/04/30(木) 17:00</span>",
        }
        table = "".join(
            f'<tr><td class="ui-widget-header"><label>{label}</label></td><td>{value}</td></tr>'
            for label, value in rows.items()
        )
        return f"""<form id="bsd00702:ch" method="post" action="{_NOTICES_PATH}">
<input type="hidden" name="bsd00702:ch" value="bsd00702:ch">{_token(session)}
{_script_button(NEXT_NOTICE, "ui-button")}
<div id="bsd00702:ch:table"><table class="singleTable">{table}</table></div>
{_script_button(SHOW_FILES, "添付資料を確認") if notice.attachments else ""}</form>"""

    @staticmethod
    def _files(session: _Session) -> str:
        """The files of the open notice: a button that prepares each, and a hidden one."""
        files = session.opened.attachments if session.opened else {}
        rows = "".join(
            f"""<div class="tableDownloadRow"><div class="fileListCell downLoadCellFilNm">
{escape(name)}<span class="capacityUnitMargin">(</span>{len(content)}B)</div>
<div class="fileListCell alignRight">{prepare_button(position)}</div></div>"""
            for position, (name, content) in enumerate(files.items())
        )
        return f"""<form id="{_FILES_FORM}" method="post" action="{_NOTICES_PATH}">
<input type="hidden" name="{_FILES_FORM}" value="{_FILES_FORM}">{_token(session)}
<div class="fileListArea"><div class="fileList">{rows}</div></div></form>"""

    @staticmethod
    def _file(notice: FakeNotice, position: int) -> httpx2.Response:
        name, content = list(notice.attachments.items())[position]
        return httpx2.Response(
            200,
            content=content,
            headers={
                "content-type": guess_type(name)[0] or "application/octet-stream",
                "content-disposition": f"attachment; filename*=UTF-8''{quote(name)}",
            },
        )

    def _next(self) -> int:
        self._counter += 1
        return self._counter


def _token(session: _Session) -> str:
    return f'<input type="hidden" name="rx-token" value="{session.token}">'


def expired_answer(*, partial: bool) -> httpx2.Response:
    """The answer to a session that the portal no longer knows, as recorded from the real one."""
    notice = f"""<html><head><title>Error Page</title></head><body>
<form action="{_LOGIN_PATH}" method="post"><div id="funcContent" class="infoNmlMsgArea">
<div class="informationMain"><p class="innerInfo"><i class="iconWarningInfo"></i>
長時間操作が行われなかったため、自動的にログアウトされました。<br />
ログイン画面より再度ログイン認証を行ってください。
</p></div><button type="submit"><span class="ui-button-text">ログイン</span></button>
</div></form></body></html>"""
    if not partial:
        return httpx2.Response(200, html=f"<!DOCTYPE html>\n<!-- marker -->\n{notice}")
    text = f"""<!-- marker -->
<partial-response id="j_id1">
    <changes>
        <update id="javax.faces.ViewRoot">
            <![CDATA[
            {notice}
            ]]>
        </update>
        <update id="j_id1:javax.faces.ViewState:0">
            <![CDATA[-0:0]]>
        </update>
    </changes>
</partial-response>"""
    return httpx2.Response(200, text=text, headers={"content-type": "text/html"})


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


def prepare_button(position: int) -> str:
    """The visible button asks the portal to prepare a file; then its script presses the other."""
    row = f"{_FILES_FORM}:appendList:{position}"
    return f"""<button type="submit" id="{row}:j_idt531" name="{row}:j_idt531"
 onclick="PrimeFaces.ab({{s:&quot;{row}:j_idt531&quot;,onco:function(xhr,status,args){{
if (!args.exceptionFlg) {{ PF('button_{position}').getJQ().click() }};}}}});return false;"
><span class="ui-button-text">ui-button</span></button>
<button type="submit" class="dispNone" id="{row}:j_idt532" name="{row}:j_idt532" onclick=""
><span class="ui-button-text">非表示</span></button><script>
PrimeFaces.cw("CommandButton","button_{position}",{{id:"{row}:j_idt532",widgetVar:"button_{position}"}});
</script>"""


def _script_button(name: str, label: str) -> str:
    return f"""<button type="submit" id="{name}" name="{name}"
 onclick="PrimeFaces.ab({{s:&quot;{name}&quot;,p:&quot;{name}&quot;}});return false;"
><span class="ui-button-text">{label}</span></button>"""


def _page(content: str) -> httpx2.Response:
    return httpx2.Response(200, html=f"<!DOCTYPE html><html><body>{content}</body></html>")


def _cookie(request: httpx2.Request) -> str:
    cookies = dict(
        part.strip().split("=", 1) for part in request.headers.get("cookie", "").split(";") if part
    )
    return cookies.get("JSESSIONID", "")
