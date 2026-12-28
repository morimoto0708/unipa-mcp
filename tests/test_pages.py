from datetime import date

import pytest
from fake_portal import (
    REMINDER_BUTTON,
    SHOW_ALL,
    TRANSITION,
    expired_answer,
    prepare_button,
    survey_reminder,
    transition_script,
)

from notices_mcp.models import PageStructureError, Period
from notices_mcp.pages import (
    ListTab,
    PageKind,
    apply_partial,
    attachments,
    body_to_text,
    browser_fields,
    classify,
    form_state,
    list_tabs,
    login_form,
    may_start_on,
    menu_id,
    open_all_tab,
    parse_detail,
    parse_list,
    partial_redirect,
    reminder_confirmation,
    requested_transition,
    show_all,
    show_files,
)

TOKENS = """
<input type="hidden" name="rx-token" value="t1"><input type="hidden" name="rx-loginKey" value="k1">
<input type="hidden" name="rx-deviceKbn" value="1">
<input type="hidden" name="rx-loginType" value="">
<input type="hidden" name="javax.faces.ViewState" value="v1">"""

LOGIN = """<html><body>{message}
<form id="loginForm" name="loginForm" action="/uprx/login.xhtml" method="post">
<input type="hidden" name="loginForm" value="loginForm">
<input type="text" name="loginForm:userId"><input type="password" name="loginForm:password">
<button name="loginForm:loginButton" type="submit">ログイン</button>
<input type="hidden" name="javax.faces.ViewState" value="v0"></form></body></html>"""

ERROR = '<span class="ui-messages-error-detail">{}</span>'

PORTAL = f"""<html><body><form id="headerForm" action="/uprx/top.xhtml">{TOKENS}</form>
<form id="menuForm"><ul><li><a class="ui-menuitem-link"
 data-pfconfirmcommand="PrimeFaces.addSubmitParam('menuForm',{{'menuForm:mainMenu_menuid':'2_0_1'}})">
 <span class="ui-menuitem-text">掲示板</span></a></li>
 <li><a class="ui-menuitem-link" href="#"><span class="ui-menuitem-text">予定</span></a></li>
 </ul></form></body></html>"""

MAINTENANCE = "<html><body><h1>ただいまメンテナンス中です</h1></body></html>"
SERVER_ERROR = "<html><body><h1>500 Internal Server Error</h1><p>secret-text</p></body></html>"


@pytest.mark.parametrize("after_login", [False, True])
@pytest.mark.parametrize(
    ("html", "kind"),
    [
        (LOGIN.format(message=""), PageKind.LOGIN),
        (LOGIN.format(message=ERROR.format("  ")), PageKind.LOGIN),
        (PORTAL, PageKind.PORTAL),
        (MAINTENANCE, PageKind.UNKNOWN),
        (SERVER_ERROR, PageKind.UNKNOWN),
        (MAINTENANCE.replace("<h1>", ERROR.format("中止") + "<h1>"), PageKind.UNKNOWN),
        ("", PageKind.UNKNOWN),
    ],
)
def test_page_kinds(html: str, kind: PageKind, after_login: bool) -> None:
    assert classify(html, after_login=after_login) is kind


def test_a_page_with_an_xml_declaration_is_read_without_a_warning() -> None:
    page = '<?xml version="1.0" encoding="UTF-8" ?>\n<!DOCTYPE html>' + PORTAL
    assert classify(page, after_login=False) is PageKind.PORTAL


def test_the_notice_of_an_automatic_logout_means_that_the_session_has_expired() -> None:
    page = expired_answer(partial=False).text
    assert classify(page, after_login=False) is PageKind.EXPIRED
    assert classify(page.replace("ログアウトされました", "停止しています"), after_login=False) is (
        PageKind.UNKNOWN
    )
    answer = expired_answer(partial=True).text
    assert classify(apply_partial(PORTAL, answer), after_login=False) is PageKind.EXPIRED


def test_an_error_message_means_rejection_only_after_submitting() -> None:
    html = LOGIN.format(message=ERROR.format("ログインできません"))
    assert classify(html, after_login=True) is PageKind.LOGIN_REJECTED
    assert classify(html, after_login=False) is PageKind.LOGIN


def test_a_portal_page_that_shows_an_error_message_is_still_a_portal_page() -> None:
    html = PORTAL.replace("<body>", "<body>" + ERROR.format("入力エラー"))
    assert classify(html, after_login=True) is PageKind.PORTAL


def test_tokens_are_read_from_a_portal_page() -> None:
    state = form_state(PORTAL)
    assert state.action == "/uprx/top.xhtml"
    assert state.fields == {
        "rx-token": "t1",
        "rx-loginKey": "k1",
        "rx-deviceKbn": "1",
        "rx-loginType": "",
        "javax.faces.ViewState": "v1",
    }


def test_the_login_form_keeps_hidden_values_and_the_button() -> None:
    form = login_form(LOGIN.format(message=""))
    assert form.action == "/uprx/login.xhtml"
    assert form.fields == {
        "loginForm": "loginForm",
        "loginForm:loginButton": "",
        "javax.faces.ViewState": "v0",
    }


def test_menu_items_are_found_by_label() -> None:
    assert menu_id(PORTAL, "掲示板") == "2_0_1"


@pytest.mark.parametrize("label", ["予定", "ないもの"])
def test_a_menu_item_that_cannot_be_opened_is_an_unexpected_structure(label: str) -> None:
    with pytest.raises(PageStructureError):
        menu_id(PORTAL, label)


@pytest.mark.parametrize(
    "html",
    [
        SERVER_ERROR,
        PORTAL.replace('name="rx-token"', 'name="secret-text"'),
        PORTAL.replace('action="/uprx/top.xhtml"', ""),
    ],
)
def test_a_structure_error_names_the_rule_and_quotes_no_page_text(html: str) -> None:
    with pytest.raises(PageStructureError) as caught:
        form_state(html)
    assert caught.value.rule
    assert "secret-text" not in str(caught.value)


def _reminder(old: str = "", new: str = "") -> str:
    content = survey_reminder()
    assert old in content
    return f'<form id="funcForm">{content.replace(old, new) if old else content}</form>'


def test_a_survey_reminder_is_confirmed_like_its_button_does() -> None:
    assert reminder_confirmation(_reminder()) == {
        "javax.faces.source": REMINDER_BUTTON,
        "javax.faces.partial.execute": "@all",
        REMINDER_BUTTON: REMINDER_BUTTON,
    }


@pytest.mark.parametrize(
    "html",
    [
        PORTAL,
        LOGIN.format(message=""),
        _reminder("[Xup001]", "[Xup002]"),
        _reminder("未回答", "同意"),
        _reminder("確定", "回答する"),
        _reminder("PrimeFaces.ab(", "other("),
        _reminder("<button", '<input type="radio" name="funcForm:answer"><button'),
        _reminder("<button", '<input type="hidden" name="funcForm:other"><button'),
        _reminder("<button", '<textarea name="funcForm:answer"></textarea><button'),
        _reminder("<button", '<button name="funcForm:second">確定</button><button'),
        _reminder("<button", '<a href="#">確定</a><button'),
    ],
)
def test_no_other_page_is_confirmed(html: str) -> None:
    assert reminder_confirmation(html) is None


def test_a_transition_is_followed_only_if_the_page_calls_it() -> None:
    assert requested_transition(PORTAL + transition_script(called=True)) == {
        "javax.faces.source": TRANSITION,
        "javax.faces.partial.execute": TRANSITION,
        TRANSITION: TRANSITION,
    }
    assert requested_transition(PORTAL + transition_script(called=False)) is None
    assert requested_transition(PORTAL + "<p>autoTransition();</p>") is None


def test_a_transition_outside_the_header_form_is_an_unexpected_structure() -> None:
    script = transition_script(called=True).replace("headerForm:", "funcForm:")
    with pytest.raises(PageStructureError):
        requested_transition(PORTAL + script)


def test_a_form_is_read_as_a_browser_would_send_it() -> None:
    html = """<form id="funcForm"><input type="hidden" name="h" value="1"><input name="text">
<input type="checkbox" name="on" checked><input type="checkbox" name="off">
<input type="radio" name="r" value="1"><input type="radio" name="r" value="2" checked>
<input name="disabled" value="x" disabled><textarea name="area">words</textarea>
<select name="chosen"><option value="a">A<option value="b" selected>B</select>
<select name="first"><option value="c">C<option value="d">D</select>
<input type="submit" name="s" value="S"><button name="b">B</button></form>
<form id="other"><input name="elsewhere" value="1"></form>"""
    assert browser_fields(html, "funcForm") == {
        "h": "1",
        "text": "",
        "on": "on",
        "r": "2",
        "area": "words",
        "chosen": "b",
        "first": "c",
    }


def _list(button: str = "", rows: int = 1) -> str:
    row = '<div class="alignRight"><input type="checkbox" name="u" checked></div>'
    return f"""<form id="funcForm"><div id="funcForm:tabArea"><ul><li><a>グループ</a></li>
<li><a>全表示</a></li><li><a>申込</a></li></ul><div class="ui-tabs-panels"><div></div>
<div id="funcForm:tabArea:1:j_idt227"><div class="ui-scrollpanel">{row * rows}</div>
<div class="keijiKensu">全12件{button}</div></div>
<div></div></div></div>
<input type="hidden" name="funcForm:tabArea_activeIndex" value="0"></form>"""


def test_each_tab_tells_how_many_notices_it_shows_and_has() -> None:
    assert list_tabs(_list(rows=2)) == {
        "グループ": ListTab(shown=0, total=None),
        "全表示": ListTab(shown=2, total=12),
        "申込": ListTab(shown=0, total=None),
    }


def test_showing_all_notices_sends_the_whole_form_and_the_button() -> None:
    button = f'<button name="{SHOW_ALL}">すべて表示する</button>'
    assert show_all(_list(button)) == {
        "u": "on",
        "funcForm:tabArea_activeIndex": "1",
        "javax.faces.source": SHOW_ALL,
        "javax.faces.partial.execute": "@all",
        "javax.faces.partial.render": "funcForm",
        SHOW_ALL: SHOW_ALL,
    }
    assert show_all(_list()) is None


def test_opening_the_tab_of_all_notices_sends_what_the_tab_does() -> None:
    assert open_all_tab(_list()) == {
        "u": "on",
        "funcForm:tabArea_activeIndex": "1",
        "javax.faces.source": "funcForm:tabArea",
        "javax.faces.partial.execute": "funcForm:tabArea",
        "javax.faces.partial.render": "funcForm:tabArea",
        "javax.faces.behavior.event": "tabChange",
        "javax.faces.partial.event": "tabChange",
        "funcForm:tabArea_newTab": "funcForm:tabArea:1:j_idt227",
        "funcForm:tabArea_tabindex": "1",
    }


def _partial(content: str) -> str:
    return f"<?xml version='1.0'?><partial-response>{content}</partial-response>"


def test_a_partial_answer_replaces_its_parts_and_all_tokens() -> None:
    page = PORTAL.replace(
        "</body>",
        """<div id="a:b"><p>old</p></div><div id="c">kept</div>
<form id="funcForm"><input name="rx-token" value="t1"></form></body>""",
    )
    merged = apply_partial(
        page,
        _partial("""<changes><update id="a:b"><![CDATA[<div id="a:b"><p>new</p>
<input name="rx-token" value="t2"></div>]]></update><update id="gone"><![CDATA[<p>x</p>]]></update>
<update id="j_id1:javax.faces.ViewState:0"><![CDATA[v2]]></update>
<eval><![CDATA[autoTransition();]]></eval></changes>"""),
    )
    assert "new" in merged
    assert "old" not in merged
    assert "kept" in merged
    fields = form_state(merged).fields
    assert (fields["rx-token"], fields["rx-loginKey"], fields["javax.faces.ViewState"]) == (
        "t2",
        "k1",
        "v2",
    )
    assert '"t1"' not in merged
    assert "autoTransition();" in merged
    assert form_state(PORTAL).fields["rx-token"] == "t1"  # the earlier page is not changed


def test_a_partial_answer_may_replace_the_whole_page_or_point_elsewhere() -> None:
    whole = _partial(
        f'<changes><update id="javax.faces.ViewRoot"><![CDATA[{PORTAL}]]></update></changes>'
    )
    assert menu_id(apply_partial("<p>old</p>", whole), "掲示板") == "2_0_1"
    assert partial_redirect(whole) is None
    moved = _partial('<redirect url="/uprx/a.xhtml?x=1&amp;y=2"></redirect>')
    assert partial_redirect(moved) == "/uprx/a.xhtml?x=1&y=2"
    with pytest.raises(PageStructureError):
        apply_partial(PORTAL, _partial("<error><error-name>secret</error-name></error>"))


def _entry(number: int, *, unread: bool, date: str = "2026/04/01") -> str:
    base = f"funcForm:tabArea:1:j_idt295:{number}"
    checked, label = ("checked", "既読にする") if unread else ("", "未読にする")
    return f"""<div class="alignRight"><dl><i class="iconColorAttention
 {"hiddenStyle" if number else ""}"></i><span class="keijiCategory">お知らせ(教務)</span>
<a class="ui-commandlink" id="{base}:j_idt301" href="#"> 題名 {number} </a>{date}</dl>
<span><div><input type="checkbox" name="{base}:j_idt318_input" checked>
<span class="ui-button-text">フラグをつける</span></div>
<div><input type="checkbox" name="{base}:j_idt319_input" {checked}>
<span class="ui-button-text">{label}</span></div></span></div>"""


def _entries(*rows: str) -> str:
    row = '<div class="alignRight"><input type="checkbox" name="u" checked></div>'
    return _list().replace(row, "".join(rows))


def test_entries_are_read_from_their_own_row() -> None:
    first, second = parse_list(_entries(_entry(0, unread=False), _entry(1, unread=True))).entries
    assert (first.title, first.category, first.posted_on) == (
        "題名 0",
        "お知らせ(教務)",
        date(2026, 4, 1),
    )
    assert (first.unread, first.attention) == (False, True)
    assert (second.unread, second.attention) == (True, False)
    link = "funcForm:tabArea:1:j_idt295:1:j_idt301"
    assert second.open_fields == {
        "javax.faces.source": link,
        "javax.faces.partial.execute": link,
        link: link,
    }
    toggle = "funcForm:tabArea:1:j_idt295:1:j_idt319"
    assert second.unread_fields == {
        "javax.faces.source": toggle,
        "javax.faces.partial.execute": toggle,
        "javax.faces.partial.render": "funcForm:tabArea",
        "javax.faces.behavior.event": "change",
        "javax.faces.partial.event": "change",
        f"{toggle}_input": "on",
    }


def test_a_list_is_complete_only_if_it_shows_as_many_entries_as_it_counts() -> None:
    rows = _entries(_entry(0, unread=False), _entry(1, unread=True))
    whole = parse_list(rows.replace("全12件", "全2件"))
    assert (len(whole.entries), whole.complete) == (2, True)
    button = f'<button name="{SHOW_ALL}">すべて表示する</button>'
    for part in ("全12件", f"全2件{button}", ""):
        assert not parse_list(rows.replace("全12件", part)).complete


@pytest.mark.parametrize(
    "row",
    [
        _entry(0, unread=True, date="soon"),
        _entry(0, unread=True).replace("既読にする", "他"),
        _entry(0, unread=True).replace("ui-commandlink", "other"),
    ],
)
def test_an_entry_that_cannot_be_read_is_an_unexpected_structure(row: str) -> None:
    with pytest.raises(PageStructureError):
        parse_list(_entries(row))


def test_the_files_of_a_notice_are_shown_by_the_button_of_its_detail() -> None:
    button = '<button type="submit" name="bsd00702:ch:{}"><span>{}</span></button>'
    detail = """<div id="bsd00702:dialogPanel"><form id="bsd00702:ch">
<input type="hidden" name="bsd00702:ch" value="bsd00702:ch">
<input type="checkbox" name="bsd00702:ch:flag" checked>{}{}</form></div>"""
    next_notice = button.format("a", "ui-button")
    assert show_files(detail.format(next_notice, button.format("b", "添付資料を確認"))) == {
        "bsd00702:ch": "bsd00702:ch",
        "bsd00702:ch:flag": "on",
        "javax.faces.source": "bsd00702:ch:b",
        "javax.faces.partial.execute": "bsd00702:ch:b",
        "bsd00702:ch:b": "bsd00702:ch:b",
    }
    assert show_files(detail.format(next_notice, "")) is None
    with pytest.raises(PageStructureError):
        show_files('<div id="bsd00702:dialogPanel"></div>')


FILES = """<form id="pkx02201:ch"><input type="hidden" name="pkx02201:ch" value="pkx02201:ch">
<div class="tableDownloadRow"><div class="downLoadCellFilNm">案内 (改訂).pdf
<span class="capacityUnitMargin">(</span>57KB)</div><div>{}</div></div></form>"""


def test_a_file_is_prepared_by_one_button_and_sent_by_the_hidden_one() -> None:
    row = "pkx02201:ch:appendList:3"
    [link] = attachments(FILES.format(prepare_button(3)))
    assert (link.file_name, link.displayed_size) == ("案内 (改訂).pdf", "57KB")
    assert link.prepare_fields == {
        "pkx02201:ch": "pkx02201:ch",
        "javax.faces.source": f"{row}:j_idt531",
        "javax.faces.partial.execute": "@all",
        f"{row}:j_idt531": f"{row}:j_idt531",
    }
    assert link.download_fields == {"pkx02201:ch": "pkx02201:ch", f"{row}:j_idt532": ""}


def test_a_file_whose_buttons_do_not_belong_together_is_an_unexpected_structure() -> None:
    for wrong in (prepare_button(3).replace("PF('button_3')", "PF('button_4')"), ""):
        with pytest.raises(PageStructureError):
            attachments(FILES.format(wrong))
    with pytest.raises(PageStructureError):
        attachments("<div></div>")


def _detail(body: str = "<p>本文</p>", extra: str = "", files: str = "") -> str:
    period = """<span>2026/04/01(水) 09:00</span><span class="fromto">～</span>
<span>2026/04/30(木) 17:00</span>"""
    rows = {
        "差出人": "学務 部",
        "カテゴリ": "お知らせ(教務)",
        "件名": " 題名\n 1 ",
        "掲示期間": period,
    }
    table = "".join(f"<tr><td><label>{k}</label></td><td>{v}</td></tr>" for k, v in rows.items())
    return f"""<form id="bsd00702:ch"><div id="bsd00702:ch:table"><table class="singleTable">
{table}<tr class="contents"><td><label>本文</label></td>
<td class="contents"><div class="fr-box fr-view">{body}</div></td></tr>{extra}</table></div>
{files}</form>"""


def test_a_detail_gives_all_fields_of_the_notice() -> None:
    notice = parse_detail(
        _detail("<p>一<b>二</b></p><table><tr><td>件名</td><td>x</td></tr></table>")
    )
    assert (notice.title, notice.sender, notice.category) == ("題名 1", "学務 部", "お知らせ(教務)")
    assert notice.period == Period("2026/04/01(水) 09:00", "2026/04/30(木) 17:00")
    assert notice.body_html.startswith("<p>一<b>二</b></p><table>")
    assert notice.body_text == "一二\n\n件名 | x"
    assert notice.attachments == ()


@pytest.mark.parametrize(
    ("start", "possible"),
    [
        ("2026/04/01(水) 09:00", True),
        ("2026/04/02(木) 09:00", False),
        ("9999/99/99", False),
        ("未定", True),
        (None, True),
    ],
)
def test_only_a_readable_other_day_contradicts_the_list(start: str | None, possible: bool) -> None:
    assert may_start_on(Period(start, None), date(2026, 4, 1)) is possible


def test_the_files_of_a_detail_are_read_or_reported_as_missing() -> None:
    button = '<button name="bsd00702:ch:b">添付資料を確認</button>'
    page = _detail(files=button) + FILES.format(prepare_button(0))
    assert [link.file_name for link in parse_detail(page).attachments] == ["案内 (改訂).pdf"]
    # The list of another notice may still be in the page.
    assert parse_detail(_detail() + FILES.format(prepare_button(0))).attachments == ()
    with pytest.raises(PageStructureError):
        parse_detail(_detail(files=button))


def test_a_row_that_nobody_knows_is_kept_with_the_body() -> None:
    extra = '<tr><td><label>関連URL</label></td><td><a href="https://a.example/">見る</a></td></tr>'
    assert parse_detail(_detail(extra=extra)).body_text == (
        "本文\n\n関連URL: 見る (https://a.example/)"
    )


@pytest.mark.parametrize("label", ["件名", "本文", "差出人", "カテゴリ", "掲示期間"])
def test_a_detail_without_an_expected_row_is_an_unexpected_structure(label: str) -> None:
    with pytest.raises(PageStructureError, match=label):
        parse_detail(_detail().replace(label, "他"))


@pytest.mark.parametrize(
    ("body", "text"),
    [
        ("一<br>二<br><br>三", "一\n二\n\n三"),
        ("<p>一\n 二</p>\n<p>三<br></p>", "一 二\n\n三"),
        ("<div>一</div><div><br></div><div>二</div><div>三</div>", "一\n\n二\n三"),
        (
            '<a href="https://a.example/?x=1&amp;y=2">案内</a>へ',
            "案内 (https://a.example/?x=1&y=2)へ",
        ),
        ('<a href="https://a.example/"> https://a.example/ </a>', "https://a.example/"),
        ('<a href="mailto:a@b.example">a@b.example</a>', "a@b.example"),
        ('<a href="https://a.example/"><img src="b.png"></a>', "[image] (https://a.example/)"),
        ('<a name="x">印</a><a href="#top">上へ</a>', "印上へ"),
        ('<img src="x.png" alt="地図"><img src="y.png">', "[image: 地図][image]"),
        (
            "前<table><tr><th>日</th><th>場所</th></tr><tr><td>1日<br>午後</td><td></td></tr></table>後",
            "前\n\n日 | 場所\n1日 午後 |\n\n後",
        ),
        ("<ul><li>一</li><li>二</li></ul>", "- 一\n- 二"),
        ("<ol start='3'><li>一</li><li>二</li></ol>", "3. 一\n4. 二"),
        ("<h2>見出し</h2>文<hr>終", "見出し\n\n文\n\n終"),
        ("<pre>a\n  b</pre>", "a\n  b"),
        ("一&nbsp;&nbsp;二<!-- 秘密 --><script>x()</script><style>y{}</style>", "一  二"),
        ('<a href="https://a.example/"><p>案内</p></a>', "案内 (https://a.example/)"),
        ("<ul><li><p>一</p></li><li>二</li></ul>", "- 一\n- 二"),
        ("", ""),
    ],
)
def test_a_body_becomes_readable_text(body: str, text: str) -> None:
    assert body_to_text(body) == text


def test_a_page_without_the_notice_tabs_is_an_unexpected_structure() -> None:
    for html in (PORTAL, _list().replace("全表示", "別の名前")):
        with pytest.raises(PageStructureError):
            show_all(html)


def test_a_login_form_without_its_input_fields_is_an_unexpected_structure() -> None:
    with pytest.raises(PageStructureError):
        login_form(LOGIN.format(message="").replace("loginForm:password", "other"))
