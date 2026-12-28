"""Pure functions that turn portal pages into typed values.

A page that lacks an expected element raises PageStructureError, which names the element and never
quotes the page.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from enum import Enum
from functools import lru_cache
from html import escape, unescape

from bs4 import BeautifulSoup, Tag
from bs4.element import NavigableString

from notices_mcp.models import (
    AttachmentLink,
    ListEntry,
    NoticeDetail,
    PageStructureError,
    Period,
    PortalList,
)

USER_ID_FIELD = "loginForm:userId"
PASSWORD_FIELD = "loginForm:password"  # noqa: S105  the name of the field, not a password

ALL_TAB = "全表示"

_DETAIL_FORM = "bsd00702:ch"
_NOTICE_PANELS = ("bsd00702:dialogPanel", "pkx02201:dialogPanel")  # of a notice, of its files
_DETAIL_ROWS = ("件名", "差出人", "カテゴリ", "掲示期間", "本文")
FILES_FORM = "pkx02201:ch"

_TOKEN_FIELDS = (
    "rx-token",
    "rx-loginKey",
    "rx-deviceKbn",
    "rx-loginType",
    "javax.faces.ViewState",
)
_TRANSITION_CALL = re.compile(r"\bautoTransition\(\s*\)\s*;")
_TRANSITION_SOURCE = re.compile(
    r'\bautoTransition\s*=\s*function\s*\(\)\s*\{\s*PrimeFaces\.ab\(\{s:"(headerForm:[\w:-]+)"'
)
_TOTAL = re.compile(r"全\s*(\d+)\s*件")
_XML_DECLARATION = re.compile(r"^\s*<\?xml[^>]*\?>")
_UPDATE = re.compile(r'<update id="([^"]+)">\s*<!\[CDATA\[(.*?)\]\]>\s*</update>', re.DOTALL)
_EVAL = re.compile(r"<eval><!\[CDATA\[(.*?)\]\]></eval>", re.DOTALL)
_REDIRECT = re.compile(r'<redirect url="([^"]+)"')
_PRESSED_NEXT = re.compile(r"PF\('(\w+)'\)\.getJQ\(\)\.click\(\)")
_BUTTON_NAME = re.compile(r'PrimeFaces\.cw\("CommandButton","(\w+)",\{id:"([^"]+)"')
_LINE, _PARAGRAPH = "\x01", "\x02"  # control characters, which HTML does not allow in a text
_GAP = re.compile(r"[ \n\x01\x02]*[\n\x01\x02][ \n\x01\x02]*")
_EDGES = " \n\x01\x02"
_SPACES = re.compile(r"[ \t\r\n\f]+")
_PARAGRAPHS = frozenset(
    {"p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "table", "blockquote", "pre", "hr"}
)
_BLOCKS = frozenset({"div", "dl", "dt", "dd", "section", "article", "header", "footer", "center"})
_DATE = re.compile(r"(\d{4})/(\d{2})/(\d{2})")
_MENU_ID = re.compile(r"'menuForm:mainMenu_menuid'\s*:\s*'([^']+)'")


class PageKind(Enum):
    LOGIN = "login"
    LOGIN_REJECTED = "login_rejected"
    EXPIRED = "expired"
    PORTAL = "portal"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class FormState:
    """Where a form is sent, and the fields that every request must carry along."""

    action: str
    fields: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class ListTab:
    """One tab of the notice list. The portal shows only the newest notices of a long tab."""

    shown: int
    total: int | None


def classify(html: str, *, after_login: bool) -> PageKind:
    """Tell what a page is. `after_login` means that it answers submitted credentials."""
    page = _parse(html)
    if page.select_one("form#headerForm input[name=rx-token]"):
        return PageKind.PORTAL
    notice = page.select_one("div.infoNmlMsgArea p.innerInfo")
    if notice and "自動的にログアウトされました" in notice.get_text():
        return PageKind.EXPIRED
    if not page.select_one("form#loginForm"):
        return PageKind.UNKNOWN
    messages = page.select("span.ui-messages-error-detail")
    if after_login and any(message.get_text(strip=True) for message in messages):
        return PageKind.LOGIN_REJECTED
    return PageKind.LOGIN


def form_state(html: str) -> FormState:
    """Read the tokens that the next request to the portal must send."""
    form = _require(_parse(html), "form#headerForm")
    fields = {
        name: _attribute(_require(form, f'input[name="{name}"]'), "value") for name in _TOKEN_FIELDS
    }
    return FormState(_attribute(form, "action"), fields)


def login_form(html: str) -> FormState:
    """Read the login form as a browser would send it, without the user ID and the password."""
    form = _require(_parse(html), "form#loginForm")
    for name in (USER_ID_FIELD, PASSWORD_FIELD):
        _require(form, f'input[name="{name}"]')
    fields = _successful_controls(form)
    for button in form.select("button[name]"):
        fields[_attribute(button, "name")] = str(button.get("value") or "")
    for name in (USER_ID_FIELD, PASSWORD_FIELD):
        del fields[name]
    return FormState(_attribute(form, "action"), fields)


def browser_fields(html: str, form: str) -> dict[str, str]:
    """All fields of a form as a browser sends them, without its buttons.

    The list holds the read state of every notice in checkboxes. In a form, a checkbox that
    is left out means switched off, so requests from the list must carry all of them.
    """
    found = _parse(html).find("form", id=form)  # the ID may contain colons
    if found is None:
        raise PageStructureError(f"form#{form}")
    return _successful_controls(found)


def menu_id(html: str, label: str) -> str:
    """Find the identifier of a main menu item by its visible label."""
    for link in _parse(html).select("a.ui-menuitem-link[data-pfconfirmcommand]"):
        if link.get_text(strip=True) == label:
            found = _MENU_ID.search(_attribute(link, "data-pfconfirmcommand"))
            if found:
                return found[1]
    raise PageStructureError("main menu item")


def reminder_confirmation(html: str) -> dict[str, str] | None:
    """The fields that confirm the reminder of unanswered surveys, or None for any other page.

    Every detail must match the recorded page, so that nothing else is ever confirmed. The form of
    the reminder has no field for an answer, only the button.
    """
    page = _parse(html)
    title, form = page.select_one("#funcHeader h2"), page.select_one("form#funcForm")
    if title is None or form is None:
        return None
    heading = title.get_text(strip=True)
    if "未回答" not in heading or not heading.endswith("[Xup001]"):
        return None
    controls = [
        control
        for control in form.select("a, button, input, select, textarea")
        if control.name != "input"
        or control.get("type") != "hidden"
        or control.get("name") not in ("funcForm", *_TOKEN_FIELDS)
    ]
    if len(controls) != 1 or controls[0].name != "button":
        return None
    button = controls[0]
    name = button.get("name")
    if not isinstance(name, str) or button.get_text(strip=True) != "確定":
        return None
    if button.get("onclick") != f'PrimeFaces.ab({{s:"{name}"}});return false;':
        return None
    return _trigger(name, execute="@all")


def requested_transition(html: str) -> dict[str, str] | None:
    """The fields for the header form if the page's script moves on to another page by itself."""
    # get_text() is empty for scripts parsed by html5lib
    scripts = [script.string or "" for script in _parse(html).select("script")]
    if not any(_TRANSITION_CALL.search(script) for script in scripts):
        return None
    for script in scripts:
        if source := _TRANSITION_SOURCE.search(script):
            return _trigger(source[1], execute=source[1])
    raise PageStructureError("automatic transition")


def list_tabs(html: str) -> dict[str, ListTab]:
    """How many notices each tab of the list shows and how many it has, by its label."""
    tabs: dict[str, ListTab] = {}
    for label, panel in _tab_panels(html).items():
        count = panel.select_one("div.keijiKensu")
        total = _TOTAL.search(count.get_text()) if count else None
        shown = len(panel.select("div.ui-scrollpanel > div.alignRight"))
        tabs[label] = ListTab(shown, int(total[1]) if total else None)
    return tabs


def parse_list(html: str) -> PortalList:
    """The tab of all notices, each entry read from its own row."""
    panels = _tab_panels(html)
    if ALL_TAB not in panels:
        raise PageStructureError("tab of all notices")
    rows = panels[ALL_TAB].select("div.ui-scrollpanel > div.alignRight")
    entries = tuple(_list_entry(row) for row in rows)
    total = list_tabs(html)[ALL_TAB].total
    # Without a total nobody knows whether something is missing, so that is not complete either.
    return PortalList(entries, complete=total == len(entries) and show_all(html) is None)


def _list_entry(row: Tag) -> ListEntry:
    link = _require(row, "dl a.ui-commandlink")
    posted_on = _DATE.fullmatch(str(link.next_sibling or "").strip())
    if posted_on is None:
        raise PageStructureError("posting date of an entry")
    attention = _require(row, "i.iconColorAttention").get("class") or ()
    toggle, unread = _read_toggle(row)
    return ListEntry(
        title=" ".join(link.get_text().split()),
        category=_require(row, ".keijiCategory").get_text(strip=True),
        unread=unread,
        attention="hiddenStyle" not in attention,
        posted_on=date(*(int(part) for part in posted_on.groups())),
        portal_id=None,
        open_fields=_trigger(_attribute(link, "id"), execute=_attribute(link, "id")),
        unread_fields={
            **_event(toggle.removesuffix("_input"), "change"),
            "javax.faces.partial.render": "funcForm:tabArea",
            toggle: "on",
        },
    )


def _read_toggle(row: Tag) -> tuple[str, bool]:
    """The checkbox for the read state, told apart from the one for the flag by its label."""
    for box in row.select('input[type="checkbox"][name]'):
        label = box.parent.select_one(".ui-button-text") if box.parent else None
        if label and label.get_text(strip=True) in ("既読にする", "未読にする"):
            return _attribute(box, "name"), box.has_attr("checked")
    raise PageStructureError("read state of an entry")


def show_all(html: str) -> dict[str, str] | None:
    """The fields that make the list show all notices, or None if it already does."""
    panels = _tab_panels(html)
    if ALL_TAB not in panels:
        raise PageStructureError("tab of all notices")
    for button in panels[ALL_TAB].select("div.keijiKensu button[name]"):
        if button.get_text(strip=True) == "すべて表示する":
            return {
                **browser_fields(html, "funcForm"),
                "funcForm:tabArea_activeIndex": str(list(panels).index(ALL_TAB)),
                **_trigger(_attribute(button, "name"), execute="@all"),
                "javax.faces.partial.render": "funcForm",
            }
    return None


def open_all_tab(html: str) -> dict[str, str]:
    """The fields that a browser sends when the tab of all notices is opened."""
    panels = _tab_panels(html)
    if ALL_TAB not in panels:
        raise PageStructureError("tab of all notices")
    index = str(list(panels).index(ALL_TAB))
    return {
        **browser_fields(html, "funcForm"),
        "funcForm:tabArea_activeIndex": index,
        **_event("funcForm:tabArea", "tabChange"),
        "javax.faces.partial.render": "funcForm:tabArea",
        "funcForm:tabArea_newTab": _attribute(panels[ALL_TAB], "id"),
        "funcForm:tabArea_tabindex": index,
    }


def without_notice(html: str) -> str:
    """The page without the notice that was opened last, and without its files.

    So an answer that lacks the next one cannot be mistaken for it.
    """
    page = parse(html)  # not the cached copy, because it is changed here
    for name in _NOTICE_PANELS:
        if panel := page.find(id=name):
            panel.clear()
    return str(page)


def show_files(html: str) -> dict[str, str] | None:
    """The fields that make an open notice show its files, or None if it has no such button.

    Other buttons of the detail open the next notice, so this one is found by its label only.
    """
    fields = browser_fields(html, _DETAIL_FORM)
    for button in _parse(html).select("button[name]"):
        name = _attribute(button, "name")
        if name.startswith(f"{_DETAIL_FORM}:") and button.get_text(strip=True) == "添付資料を確認":
            return {**fields, **_trigger(name, execute=name)}
    return None


def parse_detail(html: str) -> NoticeDetail:
    """The open notice. If it has files, the request of `show_files` must have been sent before."""
    table = _require(_parse(html), r"#bsd00702\:ch\:table table.singleTable")
    cells: dict[str, Tag] = {}
    unknown: list[tuple[str, Tag]] = []
    for row in table.select(":scope > tbody > tr"):
        columns = row.select(":scope > td")
        if len(columns) != 2:
            raise PageStructureError("rows of a notice")
        label = columns[0].get_text(strip=True)
        if label in _DETAIL_ROWS and label not in cells:
            cells[label] = columns[1]
        else:
            unknown.append((label, columns[1]))
    for name in _DETAIL_ROWS:
        if name not in cells:
            raise PageStructureError(f"row {name} of a notice")
    title, sender, category = (
        " ".join(cells[name].get_text().split()) for name in ("件名", "差出人", "カテゴリ")
    )
    body = cells["本文"]
    body_html = (body.select_one("div.fr-view") or body).decode_contents()
    for label, value in unknown:  # no recorded notice had more rows, but nothing may get lost
        body_html += f"<p>{escape(label)}: {value.decode_contents()}</p>"
    return NoticeDetail(
        title=title,
        sender=sender,
        category=category,
        period=_period(cells["掲示期間"]),
        body_html=body_html,
        body_text=body_to_text(body_html),
        attachments=attachments(html) if show_files(html) else (),
    )


def _period(cell: Tag) -> Period:
    mark = cell.select_one("span.fromto")
    if mark is None:
        return Period(cell.get_text(strip=True) or None, None)
    start = "".join(part.get_text() for part in reversed(list(mark.previous_siblings))).strip()
    end = "".join(part.get_text() for part in mark.next_siblings).strip()
    return Period(start or None, end or None)


def may_start_on(period: Period, day: date | None) -> bool:
    """Whether nothing in the period contradicts this first day. An unreadable start does not."""
    start = _DATE.match(period.start or "")
    return start is None or day is None or start.group() == f"{day:%Y/%m/%d}"


def body_to_text(body_html: str) -> str:
    """Convert a body to text that keeps its lines, links, tables, and names of images."""
    body = parse(body_html).body
    text = _GAP.sub(_line_breaks, _text(body)) if body else ""
    lines = text.replace("\xa0", " ").strip().split("\n")
    return "\n".join(line.rstrip() for line in lines)


def _text(node: Tag) -> str:
    """The text of an element. `_LINE` and `_PARAGRAPH` mark the edges of blocks."""
    content = ""
    for child in node.children:
        if isinstance(child, Tag):
            content += _text(child)
        elif type(child) is NavigableString:  # not a comment
            preformatted = node.name == "pre"
            content += child.replace(" ", "\xa0") if preformatted else _SPACES.sub(" ", str(child))
    match node.name:
        case "br":
            return "\n"
        case "script" | "style":
            return ""
        case "img":
            alt = str(node.get("alt") or "").strip()
            return f"[image: {alt}]" if alt else "[image]"
        case "a":
            address = str(node.get("href") or "").strip()
            label = _GAP.sub(" ", content).strip()
            if address.startswith(("#", "javascript:")) or address.removeprefix("mailto:") == label:
                address = ""
            return f"{label} ({address})" if address else content
        case "td" | "th":
            return " ".join(_GAP.sub(" ", content).split("\n")).strip()
        case "tr":
            cells = node.find_all(["td", "th"], recursive=False)
            return _LINE + " | ".join(_text(cell) for cell in cells) + _LINE
        case "li":
            return f"{_LINE}{_list_mark(node)} {content.strip(_EDGES)}{_LINE}"
        case _ if node.name in _PARAGRAPHS:
            return f"{_PARAGRAPH}{content}{_PARAGRAPH}"
        case _ if node.name in _BLOCKS:
            return f"{_LINE}{content}{_LINE}"
        case _:
            return content


def _list_mark(item: Tag) -> str:
    if item.parent is None or item.parent.name != "ol":
        return "-"
    first = str(item.parent.get("start") or "")
    before = len(item.find_previous_siblings("li"))
    return f"{(int(first) if first.isdecimal() else 1) + before}."


def _line_breaks(gap: re.Match[str]) -> str:
    """How many line breaks a browser shows where blocks and <br> meet."""
    marks = gap[0].replace(" ", "")
    if _PARAGRAPH in marks:
        return "\n\n"
    breaks = marks.count("\n")
    if _LINE in marks and marks[0] != "\n":  # a <br> at the end of a block shows nothing
        breaks += 1
    return "\n" * min(max(breaks, 1), 2)


def attachments(html: str) -> tuple[AttachmentLink, ...]:
    """The files of an open notice, after the request of `show_files`.

    A file takes two requests. The visible button makes the portal prepare the file, and its
    script then presses a hidden button, which receives it. The fields of both hold the tokens of
    this page, so `download_fields` must be read again after the first request.
    """
    fields = browser_fields(html, FILES_FORM)
    rows = _parse(html).find("form", id=FILES_FORM)
    assert rows is not None  # noqa: S101  browser_fields has found it
    return tuple(_attachment(row, fields) for row in rows.select("div.tableDownloadRow"))


def _attachment(row: Tag, fields: Mapping[str, str]) -> AttachmentLink:
    bracket = _require(row, "div.downLoadCellFilNm span.capacityUnitMargin")
    name = "".join(part.get_text() for part in reversed(list(bracket.previous_siblings)))
    size = "".join(part.get_text() for part in bracket.next_siblings)
    scripts = "".join(script.string or "" for script in row.select("script"))
    ids = dict(_BUTTON_NAME.findall(scripts))
    buttons = {_attribute(button, "name"): button for button in row.select("button[name]")}
    for visible, button in buttons.items():
        pressed = _PRESSED_NEXT.search(str(button.get("onclick") or ""))
        hidden = ids.get(pressed[1]) if pressed else None
        if hidden in buttons:
            return AttachmentLink(
                file_name=name.strip(),
                displayed_size=size.strip().removesuffix(")") or None,
                prepare_fields={**fields, **_trigger(visible, execute="@all")},
                download_fields={**fields, hidden: ""},
            )
    raise PageStructureError("buttons of a file")


def is_partial(answer: str) -> bool:
    return "<partial-response" in answer[:500]


def partial_redirect(answer: str) -> str | None:
    """Where a partial answer sends the browser, if it does."""
    found = _REDIRECT.search(answer)
    return unescape(found[1]) if found else None


def partial_updates(answer: str) -> list[tuple[str, str]]:
    """The parts of a page that a partial answer replaces, by element ID."""
    return _UPDATE.findall(answer)


def apply_partial(html: str, answer: str) -> str:
    """Put the changes of a partial answer into the page, as the portal's script does."""
    updates = partial_updates(answer)
    if not updates:
        raise PageStructureError("partial answer")
    page = parse(html)  # not the cached copy, because it is changed here
    tokens: dict[str, str] = {}
    for target, content in updates:
        if "javax.faces.ViewState" in target:
            tokens["javax.faces.ViewState"] = content
            continue
        part = parse(content)
        for name in _TOKEN_FIELDS:
            if field := part.select_one(f'input[name="{name}"]'):
                tokens[name] = _attribute(field, "value")
        if target == "javax.faces.ViewRoot":
            page = part
        elif (old := page.find(id=target)) and part.body:
            old.replace_with(*list(part.body.contents))
    for name, value in tokens.items():
        for field in page.select(f'input[name="{name}"]'):
            field["value"] = value
    if page.body:
        for code in _EVAL.findall(answer):
            script = page.new_tag("script")
            script.string = code
            page.body.append(script)
    return str(page)


def _tab_panels(html: str) -> dict[str, Tag]:
    area = _require(_parse(html), r"#funcForm\:tabArea")
    labels = [label.get_text(strip=True) for label in area.select(":scope > ul > li")]
    panels = area.select(":scope > div.ui-tabs-panels > div")
    if len(labels) != len(panels):
        raise PageStructureError("tabs of the notice list")
    return dict(zip(labels, panels, strict=True))


def _successful_controls(form: Tag) -> dict[str, str]:
    fields: dict[str, str] = {}
    for control in form.select("input[name], select[name], textarea[name]"):
        kind = control.get("type")
        if control.has_attr("disabled") or kind in ("submit", "button", "image", "reset", "file"):
            continue
        name = _attribute(control, "name")
        if control.name == "select":
            options = control.select("option[selected]") or control.select("option")
            if options:
                fields[name] = str(options[0].get("value", options[0].get_text(strip=True)))
        elif control.name == "textarea":
            fields[name] = control.get_text()
        elif kind not in ("checkbox", "radio"):
            fields[name] = str(control.get("value") or "")
        elif control.has_attr("checked"):
            fields[name] = str(control.get("value", "on"))
    return fields


def _event(source: str, name: str) -> dict[str, str]:
    """What PrimeFaces sends when something happens to a component, such as a changed value."""
    return {
        "javax.faces.source": source,
        "javax.faces.partial.execute": source,
        "javax.faces.behavior.event": name,
        "javax.faces.partial.event": name,
    }


def _trigger(source: str, *, execute: str) -> dict[str, str]:
    """What PrimeFaces sends for a component, without asking for a partial page."""
    return {
        "javax.faces.source": source,
        "javax.faces.partial.execute": execute,
        source: source,
    }


def parse(html: str) -> BeautifulSoup:
    """Parse by the rules of browsers. The portal's pages start with an XML declaration."""
    return BeautifulSoup(_XML_DECLARATION.sub("", html, count=1), "html5lib")


@lru_cache(maxsize=2)  # one page is usually read by several functions in a row
def _parse(html: str) -> BeautifulSoup:
    return parse(html)


def _require(parent: Tag, selector: str) -> Tag:
    found = parent.select_one(selector)
    if found is None:
        raise PageStructureError(selector)
    return found


def _attribute(tag: Tag, name: str) -> str:
    value = tag.get(name)
    if not isinstance(value, str):
        raise PageStructureError(f"{tag.name}[{name}]")
    return value
