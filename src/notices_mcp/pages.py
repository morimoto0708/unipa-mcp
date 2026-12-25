"""Pure functions that turn portal pages into typed values.

A page that lacks an expected element raises PageStructureError, which names the element and never
quotes the page.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache

from bs4 import BeautifulSoup, Tag

from notices_mcp.models import PageStructureError

USER_ID_FIELD = "loginForm:userId"
PASSWORD_FIELD = "loginForm:password"  # noqa: S105  the name of the field, not a password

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
_MENU_ID = re.compile(r"'menuForm:mainMenu_menuid'\s*:\s*'([^']+)'")


class PageKind(Enum):
    LOGIN = "login"
    LOGIN_REJECTED = "login_rejected"
    PORTAL = "portal"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class FormState:
    """Where a form is sent, and the fields that every request must carry along."""

    action: str
    fields: Mapping[str, str]


def classify(html: str, *, after_login: bool) -> PageKind:
    """Tell what a page is. `after_login` means that it answers submitted credentials."""
    page = _parse(html)
    if page.select_one("form#headerForm input[name=rx-token]"):
        return PageKind.PORTAL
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
    fields: dict[str, str] = {}
    for control in form.select("input[name][value], button[name]"):
        name = _attribute(control, "name")
        unchecked = control.get("type") in ("checkbox", "radio") and not control.has_attr("checked")
        if name not in (USER_ID_FIELD, PASSWORD_FIELD) and not unchecked:
            fields[name] = str(control.get("value") or "")
    return FormState(_attribute(form, "action"), fields)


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


def _trigger(source: str, *, execute: str) -> dict[str, str]:
    """What PrimeFaces sends for a component, without asking for a partial page."""
    return {
        "javax.faces.source": source,
        "javax.faces.partial.execute": execute,
        source: source,
    }


@lru_cache(maxsize=2)  # one page is usually read by several functions in a row
def _parse(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "html5lib")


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
