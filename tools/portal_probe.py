"""Shows the structure of the real portal pages without showing what they say.

The Student runs this on their own machine. Raw pages stay in the output directory. The report
keeps tags, identifiers, and the shape of texts; only the report may be shared.

    uv run python tools/portal_probe.py STEP

list        show all entries of the notice list; opens no notice
unread      mark one read notice as unread and as read again; opens no notice
detail      open one notice, and mark it as unread again if opening marked it as read
attachment  the same, and receive one attachment without keeping it
expired     ask for pages with a discarded session; opens no notice

The probe touches only a notice that the Student chooses and confirms. Like the server, it confirms
the reminder of unanswered surveys if it appears after login.
"""

import argparse
import asyncio
import json
import os
import re
import sys
import unicodedata
from collections import Counter
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime
from getpass import getpass
from itertools import groupby
from pathlib import Path
from typing import Protocol

import httpx2
from bs4 import Tag
from bs4.element import NavigableString, PreformattedString
from pydantic import SecretStr

from notices_mcp.config import check_portal_url
from notices_mcp.models import (
    CallContext,
    Clock,
    Deadline,
    ListEntry,
    NoticesError,
    SessionExpired,
)
from notices_mcp.pacer import Pacer, SystemClock
from notices_mcp.pages import (
    ALL_TAB,
    ListTab,
    browser_fields,
    classify,
    is_partial,
    list_entries,
    list_tabs,
    open_all_tab,
    parse,
    partial_updates,
    requested_transition,
    show_all,
    show_files,
)
from notices_mcp.session import DownloadRequest, PortalPage, PortalSession

OUTPUT = Path(__file__).resolve().parent.parent / "probe-output"
NOTICE_PAGE = PortalPage(menu_label="掲示板")

# Fixed words of the portal's screens. They are shown only if they are a whole text by themselves.
# fmt: off
UI_WORDS = frozenset({
    "掲示板", "掲示", "件名", "タイトル", "差出人", "カテゴリ", "カテゴリー",
    "掲示期間", "掲示日", "掲示開始日", "掲示終了日", "公開日", "登録日", "更新日",
    "日付", "本文", "内容", "添付", "添付ファイル", "ファイル", "すべて",
    "全て", "全表示", "全件", "全件表示", "一覧", "新着", "未読",
    "既読", "重要", "注目", "フラグ", "個人", "個人宛", "個別",
    "呼出", "呼び出し", "お知らせ", "検索", "次へ", "前へ", "次",
    "前", "最初", "最後", "件", "もっと見る", "閉じる", "戻る",
    "未回答アラート", "確定", "添付資料を確認", "印刷",
    "ログイン", "ログアウト", "未読にする", "既読にする", "ダウンロード", "一括ダウンロード",
})
# fmt: on
_SHAPES = "漢かカ※"
_KINDS = (
    ("9", re.compile(r"\d")),
    ("A", re.compile(r"[A-Za-z]")),
    ("か", re.compile(r"[\u3041-\u309f]")),
    ("カ", re.compile(r"[\u30a0-\u30ff\uff66-\uff9f]")),
    ("漢", re.compile(r"[\u3400-\u9fff々]")),
)
_IDENTIFIER = re.compile(r"[\w:.\- ]+", re.ASCII)
_COMPONENT_ID = re.compile(r"[A-Za-z][\w-]*(:[\w-]+)+", re.ASCII)
_PAGE_PATH = re.compile(r"/[\w./-]+", re.ASCII)
_CODE = re.compile(r"""'[^']*'|"[^"]*"|[^'"]+|['"]""")
_SESSION_COOKIE = re.compile(r"(JSESSIONID=)([^;]+)")
_FILES = r"#pkx02201\:dialogPanel"
_SUBMIT = re.compile(r"PrimeFaces\.addSubmitParam\('([^']+)',\s*\{(.*?)\}\)\.submit\('", re.DOTALL)
_PARAMETER = re.compile(r"'([^']+)'\s*:\s*'([^']*)'")
_SHORT = 24
_FULL_GROUP = 12  # larger groups of similar elements are cut to their first rows
_ROWS = 3


class UnsafeReportError(Exception):
    """The report still contains something that might be content of a page."""


@dataclass(frozen=True)
class ProbeResult:
    report: Path
    problem: str | None


# --- Redaction -----------------------------------------------------------------------------


def shape(text: str) -> str:
    """Replace every character by its kind; for long texts tell only the length and the kinds."""
    text = " ".join(text.split())
    if text in UI_WORDS:
        return text
    kinds = [_kind(character) for character in text]
    if len(kinds) <= _SHORT:
        return "".join(kinds)
    order = [symbol for symbol, _ in _KINDS]
    found = [symbol for symbol in order if symbol in kinds]
    if any(kind not in order and kind != " " for kind in kinds):
        found.append("other")
    return f"<{len(kinds)} chars: {' '.join(found)}>"


def describe_page(html: str) -> list[str]:
    """List the elements of a page, indented by depth, without any of its texts and values."""
    return list(_describe(parse(html), 0))


def check_report(report: str, secrets: Iterable[str]) -> None:
    """Refuse a report with leftover text. A second barrier in case the redaction has a gap."""
    for run in re.findall(r"[^\x00-\x7f]+", report):
        if run not in UI_WORDS and run.strip(_SHAPES):
            raise UnsafeReportError("the report contains text that is not a known screen word")
    if any(set(number) != {"9"} for number in re.findall(r"\d{4,}", report)):
        raise UnsafeReportError("the report contains a long number")
    if any(secret.lower() in report.lower() for secret in secrets if secret):
        raise UnsafeReportError("the report contains a credential or the portal's address")


def _kind(character: str) -> str:
    for symbol, pattern in _KINDS:
        if pattern.match(character):
            return symbol
    return character if character.isascii() else "※"


def _mask_numbers(text: str) -> str:
    return re.sub(r"\d{4,}", lambda number: "9" * len(number[0]), text)


def _identifier(value: str) -> str:
    return _mask_numbers(value) if _IDENTIFIER.fullmatch(value) else shape(value)


def _code(source: str) -> str:
    """Keep the form of a script call, but not the strings in it."""

    def part(token: str) -> str:
        if len(token) > 1 and token[0] in "'\"":
            inner = token[1:-1]
            kept = _COMPONENT_ID.fullmatch(inner)
            return token[0] + (_identifier(inner) if kept else shape(inner)) + token[0]
        return re.sub(r"[^\x00-\x7f]", "※", _mask_numbers(token))

    return " ".join("".join(part(token) for token in _CODE.findall(source)).split())


def _attribute(name: str, value: str) -> str:
    if name in ("id", "name", "type", "role", "for"):
        shown = _identifier(value)
    elif name.startswith(("on", "data-pf")):
        shown = _code(value)
    elif name == "action":
        shown = _path(value)
    elif not value:
        return name
    else:
        shown = shape(value)
    return f'{name}="{shown}"'


def _path(address: str) -> str:
    path = address.partition(";")[0].partition("?")[0]
    return _mask_numbers(path) if _PAGE_PATH.fullmatch(path) and "." in path else shape(path)


def _signature(tag: Tag) -> str:
    classes = tag.get("class") or ""
    names = classes.split() if isinstance(classes, str) else classes
    return ".".join([tag.name, *(_identifier(name) for name in names)])


def _describe(parent: Tag, depth: int) -> Iterator[str]:
    indent = "  " * depth
    children = [
        child
        for child in parent.children
        if isinstance(child, Tag)
        or (
            isinstance(child, NavigableString)
            and not isinstance(child, PreformattedString)
            and child.strip()
        )
    ]
    for key, group in groupby(children, lambda child: _group_key(child)):
        siblings = list(group)
        shown = siblings if len(siblings) <= _FULL_GROUP else siblings[:_ROWS]
        for child in shown:
            if not isinstance(child, Tag):
                yield f"{indent}'{shape(str(child))}'"
                continue
            attributes = " ".join(
                _attribute(name, value if isinstance(value, str) else " ".join(value))
                for name, value in child.attrs.items()
                if name != "class"
            )
            yield indent + _signature(child) + (f"[{attributes}]" if attributes else "")
            if child.name in ("script", "style"):
                yield f"{indent}  <{len(child.string or ''):,} chars of code>"
            else:
                yield from _describe(child, depth + 1)
        if len(siblings) > len(shown):
            yield f"{indent}{key} ... {len(siblings) - len(shown)} more"


def _group_key(child: Tag | NavigableString) -> str:
    return _signature(child) if isinstance(child, Tag) else "text"


# --- Files ---------------------------------------------------------------------------------


def _write_private(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(descriptor, "w", encoding="utf-8") as file:
        file.write(text)


class FileStateStore:
    """Keeps the hourly limit and a login stop between runs of the probe."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._values: dict[str, str] = {}
        self._requests: list[datetime] = []
        if path.exists():
            stored = json.loads(path.read_text(encoding="utf-8"))
            self._values = stored["values"]
            self._requests = [datetime.fromisoformat(at) for at in stored["requests"]]

    def get(self, key: str) -> str | None:
        return self._values.get(key)

    def set(self, key: str, value: str | None) -> None:
        if value is None:
            self._values.pop(key, None)
        else:
            self._values[key] = value
        self._save()

    def log_request(self, at: datetime) -> None:
        self._requests = [*self._requests[-999:], at]
        self._save()

    def requests_since(self, at: datetime) -> list[datetime]:
        return [sent for sent in self._requests if sent > at]

    def _save(self) -> None:
        requests = [at.isoformat() for at in self._requests]
        _write_private(self._path, json.dumps({"values": self._values, "requests": requests}))


# --- Recording -----------------------------------------------------------------------------


@dataclass(frozen=True)
class _Answer:
    method: str
    path: str
    status: int
    media_type: str
    disposition: str  # only the names of its parameters
    size: int
    html: str  # empty for files
    described: bool


class _Recorder(httpx2.AsyncBaseTransport):
    """Passes requests on and keeps the pages. Never keeps what was sent, and no files."""

    def __init__(self, inner: httpx2.AsyncBaseTransport) -> None:
        self._inner = inner
        self.answers: list[_Answer] = []
        self.describe = False
        self.discard_session = False

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if self.discard_session:
            stale = _SESSION_COOKIE.sub(
                lambda cookie: cookie[1] + "0" * len(cookie[2]), request.headers.get("cookie", "")
            )
            request.headers["cookie"] = stale
        response = await self._inner.handle_async_request(request)
        if not isinstance(response.stream, httpx2.AsyncByteStream):
            raise TypeError("the transport must answer with an asynchronous stream")
        raw = b"".join([chunk async for chunk in response.stream])
        await response.aclose()
        copy = httpx2.Response(response.status_code, headers=response.headers, content=raw)
        media_type = response.headers.get("content-type", "").partition(";")[0]
        disposition = response.headers.get("content-disposition", "")
        is_page = not disposition and media_type.startswith(("text/", "application/xhtml"))
        self.answers.append(
            _Answer(
                method=request.method,
                path=request.url.path,
                status=copy.status_code,
                media_type=media_type,
                disposition=", ".join(re.findall(r"(\w+\*?)=", disposition)),
                size=len(raw),
                html=copy.text if is_page else "",
                described=self.describe,
            )
        )
        return httpx2.Response(response.status_code, headers=response.headers, content=raw)

    async def aclose(self) -> None:
        await self._inner.aclose()


# --- Steps ---------------------------------------------------------------------------------


class Person(Protocol):
    """The Student at the terminal."""

    def choose(self, entries: Sequence[ListEntry]) -> ListEntry | None: ...
    def confirm(self, question: str) -> bool: ...


class ProbeProblemError(Exception):
    """A step ended without the expected result. The message contains no portal text."""


@dataclass
class _Visit:
    session: PortalSession
    pacer: Pacer
    clock: Clock
    recorder: _Recorder
    person: Person
    summary: list[str]

    @asynccontextmanager
    async def call(self) -> AsyncGenerator[CallContext]:
        """One turn at the portal. Never held while the person is asked for something."""
        call = CallContext(Deadline.after(120, self.clock))
        async with self.pacer.lane(call.deadline):
            yield call

    async def full_list(self) -> str:
        async with self.call() as call:
            return await _show_all(
                self.session, await self.session.open_page(NOTICE_PAGE, call), call
            )

    async def set_unread(self, html: str, entry: ListEntry, unread: bool) -> tuple[str, ListEntry]:
        """Use the toggle on the open list, and return a fresh list with its entry."""
        fields = {**browser_fields(html, "funcForm"), **entry.unread_fields}
        if not unread:
            del fields[f"{fields['javax.faces.source']}_input"]
        async with self.call() as call:
            await self.session.update(html, fields, call)
        html = await self.full_list()
        return html, _find(html, entry)


async def _list_step(visit: _Visit) -> None:
    visit.recorder.describe = True
    async with visit.call() as call:
        first = await visit.session.open_page(NOTICE_PAGE, call)
        last = await _show_all(visit.session, first, call)
    before, after = list_tabs(first), list_tabs(last)
    visit.summary += _summary(before, after, last)
    everything = after.get(ALL_TAB, ListTab(0, None))
    if {tab: count.total for tab, count in before.items()} != {
        tab: count.total for tab, count in after.items()
    }:
        raise ProbeProblemError(
            "the number of notices, for example of unread ones, changed on the way"
        )
    if everything.total is not None and everything.shown != everything.total:
        raise ProbeProblemError("the list does not show all notices")


async def _unread_step(visit: _Visit) -> None:
    html = await visit.full_list()
    entry = visit.person.choose([entry for entry in _distinct(html) if not entry.unread])
    question = "この既読の掲示を未読にし、続けて既読に戻します。"
    if entry is None or not visit.person.confirm(question):
        raise ProbeProblemError("cancelled")
    html, marked = await visit.set_unread(html, entry, True)
    visit.summary.append(f"marked as unread: {_yes(marked.unread)}")
    if not marked.unread:
        raise ProbeProblemError("the unread toggle had no effect")
    _, restored = await visit.set_unread(html, marked, False)
    visit.summary.append(f"marked as read again: {_yes(not restored.unread)}")
    if restored.unread:
        raise ProbeProblemError("the notice stays unread; mark it as read in the browser")


async def _detail_step(visit: _Visit) -> None:
    await _open_notice(visit, with_attachment=False)


async def _attachment_step(visit: _Visit) -> None:
    await _open_notice(visit, with_attachment=True)


async def _open_notice(visit: _Visit, *, with_attachment: bool) -> None:
    html = await visit.full_list()
    entry = visit.person.choose(_distinct(html))
    if entry is None or not visit.person.confirm(
        "この掲示を開きます。既読に変わったら未読に戻しますが、失敗すると既読のまま残ります。"
        if entry.unread
        else "この既読の掲示を開きます。"
    ):
        raise ProbeProblemError("cancelled")
    problem: Exception | None = None
    try:
        visit.recorder.describe = True
        async with visit.call() as call:
            fields = {**browser_fields(html, "funcForm"), **entry.open_fields}
            html = await visit.session.update(html, fields, call)
            if transition := requested_transition(html):
                visit.summary.append("the portal moved on to another page")
                html = await visit.session.submit("headerForm", transition, call)
        if with_attachment:
            await _receive_attachment(visit, html)
    except (NoticesError, ProbeProblemError) as error:
        problem = error  # the unread state comes first
    visit.recorder.describe = False
    try:
        await _restore(visit, entry)
    except NoticesError as error:
        raise ProbeProblemError(
            f"the read state could not be confirmed ({error.code}); check it in the browser"
        ) from None
    if problem:
        raise problem


async def _restore(visit: _Visit, entry: ListEntry) -> None:
    html = await visit.full_list()
    after = _find(html, entry)
    states = f"unread before: {_yes(entry.unread)}, after opening: {_yes(after.unread)}"
    if entry.unread and not after.unread:
        _, after = await visit.set_unread(html, after, True)
        states += f", after restoring: {_yes(after.unread)}"
    visit.summary.append(states)
    if entry.unread and not after.unread:
        raise ProbeProblemError("the notice was unread and is now marked as read")


async def _receive_attachment(visit: _Visit, html: str) -> None:
    """Show the files of the open notice and fetch one as a browser would."""
    button = show_files(html)
    if button is None:
        raise ProbeProblemError("the notice has no button for attachments")
    async with visit.call() as call:
        html = await visit.session.update(html, button, call)
    offered = _downloads(html)
    if not offered:
        raise ProbeProblemError("no attachment was recognized in the list of files")
    question = "添付とみられる「{}」を受信します。"
    accepted = (link for label, link in offered if visit.person.confirm(question.format(label)))
    request = next(accepted, None)
    if request is None:
        raise ProbeProblemError("the attachment was declined")
    size = 0
    async with visit.call() as call, visit.session.download(request, call) as stream:
        async for chunk in stream.chunks():
            size += len(chunk)
        visit.summary.append(
            f"file received: {size:,} bytes, announced size matches: "
            f"{'not announced' if stream.size is None else _yes(stream.size == size)}"
        )


def _downloads(html: str) -> list[tuple[str, DownloadRequest]]:
    """Links and buttons in the list of files that send a form instead of calling a script."""
    offered: list[tuple[str, DownloadRequest]] = []
    for link in parse(html).select(f"{_FILES} a, {_FILES} button[type=submit][name]"):
        code = str(link.get("onclick") or "")
        form = link.find_parent("form")
        if found := _SUBMIT.search(code):
            target, params = found[1], dict(_PARAMETER.findall(found[2]))
        elif link.name == "button" and form and "PrimeFaces.ab(" not in code:
            target, params = str(form.get("id")), {str(link["name"]): ""}
        else:
            continue
        request = DownloadRequest(target, {**browser_fields(html, target), **params})
        offered.append((link.get_text(" ", strip=True), request))
    return offered


async def _expired_step(visit: _Visit) -> None:
    visit.recorder.describe = True

    async def discarded(name: str, request: Callable[[CallContext], Awaitable[str]]) -> None:
        visit.recorder.discard_session = True
        try:
            async with visit.call() as call:
                await request(call)
            outcome = "not recognized, the page was accepted"
        except SessionExpired:
            outcome = "recognized as expired"
        except NoticesError as error:
            outcome = f"{error.code}: {error}"
        finally:
            visit.recorder.discard_session = False
        visit.summary.append(f"{name} request: {outcome}")

    async def open_list() -> str:
        visit.recorder.describe = False
        async with visit.call() as call:
            html = await visit.session.open_page(NOTICE_PAGE, call)
        visit.recorder.describe = True
        return html

    await open_list()
    top = {"rx.sync.source": "headerForm:logo", "headerForm:logo": ""}
    await discarded("page", lambda call: visit.session.submit("headerForm", top, call))
    html = await open_list()
    await discarded("script", lambda call: visit.session.update(html, open_all_tab(html), call))


STEPS: Mapping[str, Callable[[_Visit], Awaitable[None]]] = {
    "list": _list_step,
    "unread": _unread_step,
    "detail": _detail_step,
    "attachment": _attachment_step,
    "expired": _expired_step,
}


def _key(entry: ListEntry) -> tuple[str, str, date | None]:
    return entry.category, entry.title, entry.posted_on


def _distinct(html: str) -> list[ListEntry]:
    """The entries that cannot be mistaken for another one."""
    entries = list_entries(html)
    keys = Counter(_key(entry) for entry in entries)
    return [entry for entry in entries if keys[_key(entry)] == 1]


def _find(html: str, wanted: ListEntry) -> ListEntry:
    for entry in _distinct(html):
        if _key(entry) == _key(wanted):
            return entry
    raise ProbeProblemError("the notice is no longer in the list; check it in the browser")


def _yes(value: bool) -> str:
    return "yes" if value else "no"


async def _show_all(session: PortalSession, html: str, call: CallContext) -> str:
    """Open the tab of all notices, then press its button, which has no effect without the tab."""
    if show_all(html) is None:
        return html
    html = await session.update(html, open_all_tab(html), call)
    if fields := show_all(html):
        html = await session.update(html, fields, call)
    return html


def _summary(before: dict[str, ListTab], after: dict[str, ListTab], html: str) -> Iterator[str]:
    for label, first in before.items():
        last = after.get(label, ListTab(0, None))
        name = shape(label)
        if label == ALL_TAB:
            yield (
                f"{name}: {first.shown} of {first.total} shown, then {last.shown} of {last.total}"
            )
        else:
            yield f"{name}: {first.total or 0} in total, then {last.total or 0}"
    entries = Counter(
        " ".join(link.parent.get_text(" ").split())  # category, title, and date
        for link in parse(html).select(
            "div.ui-tabs-panels > div:nth-of-type(2) div.ui-scrollpanel dl a.ui-commandlink"
        )
        if link.parent
    )
    shared = sum(count for count in entries.values() if count > 1)
    yield f"entries that share category, title, and date with another: {shared}"


# --- Running -------------------------------------------------------------------------------


def run_probe(
    step: str,
    person: Person,
    base_url: str,
    user_id: SecretStr,
    password: SecretStr,
    output: Path,
    *,
    clock: Clock,
    transport: httpx2.AsyncBaseTransport,
) -> ProbeResult:
    """Log in, run one step, and report the structure of the pages that it is about."""
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    output.chmod(0o700)
    path = output / f"report-{step}.txt"
    for old in (*output.glob(f"{step}-*.html"), path):
        old.unlink(missing_ok=True)
    store = FileStateStore(output / "state.json")
    pacer = Pacer(store, clock, call_interval=10, request_interval=1, requests_per_hour=200)
    recorder = _Recorder(transport)
    session = PortalSession(
        base_url=base_url,
        user_id=user_id,
        password=password,
        pacer=pacer,
        store=store,
        clock=clock,
        transport=recorder,
    )
    visit = _Visit(session, pacer, clock, recorder, person, [])
    problem = asyncio.run(_run_step(visit, STEPS[step]))
    for number, answer in enumerate(recorder.answers, 1):
        _write_private(output / f"{step}-{number:02}.html", answer.html)
    report = "\n".join(_report(recorder.answers, problem, visit.summary)) + "\n"
    host = httpx2.URL(base_url).host
    check_report(report, [user_id.get_secret_value(), password.get_secret_value(), host])
    _write_private(path, report)
    return ProbeResult(path, problem)


async def _run_step(visit: _Visit, step: Callable[[_Visit], Awaitable[None]]) -> str | None:
    try:
        async with visit.session:
            await step(visit)
    except NoticesError as error:
        return f"{error.code}: {error}"
    except ProbeProblemError as error:
        return str(error)
    return None


def _report(
    answers: Sequence[_Answer], problem: str | None, summary: Iterable[str]
) -> Iterator[str]:
    yield f"result: {problem or 'completed'}"
    yield from summary
    for number, answer in enumerate(answers, 1):
        partial = is_partial(answer.html)
        after_login = answer.method == "POST"
        kind = "partial" if partial else classify(answer.html, after_login=after_login).value
        yield ""
        yield (
            f"=== {number}. {answer.method} {_path(answer.path)} -> {answer.status} "
            f"{answer.media_type}, {answer.size:,} bytes, "
            + (f"page kind: {kind}" if answer.html else f"disposition: {answer.disposition}")
        )
        if not answer.described:
            continue
        if not partial:
            yield from describe_page(answer.html)
            continue
        for target, content in partial_updates(answer.html):
            yield f"=== update of {_identifier(target)}"
            if "javax.faces.ViewState" not in target:
                yield from describe_page(content)


class Terminal:
    """Asks the Student. Titles are shown here only, never in the report."""

    def choose(self, entries: Sequence[ListEntry]) -> ListEntry | None:
        words = self._ask("使う掲示の件名の一部を入力してください(空欄で中止): ")
        found = [entry for entry in entries if words and _plain(words) in _plain(entry.title)]
        if not found:
            print("該当する掲示がありません。")
            return None
        for number, entry in enumerate(found[:20], 1):
            state = "未読" if entry.unread else "既読"
            print(f"{number:3}. {entry.posted_on} [{state}] {entry.category} {entry.title}")
        answer = self._ask("番号を入力してください(空欄で中止): ")
        chosen = int(answer) if answer.isdecimal() else 0
        return found[chosen - 1] if 1 <= chosen <= min(len(found), 20) else None

    def confirm(self, question: str) -> bool:
        return self._ask(f"{question} よければ yes と入力してください: ") == "yes"

    @staticmethod
    def _ask(question: str) -> str:
        try:
            return input(question).strip()
        except EOFError, KeyboardInterrupt:  # so that an opened notice can still be restored
            print()
            return ""


def _plain(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def main() -> int:
    parser = argparse.ArgumentParser(
        description="ポータル画面の構造を、文字を伏せて調べます。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""手順:
  list        一覧を全件表示する(掲示は開かない)
  unread      選んだ既読の掲示を未読にし、既読に戻す(掲示は開かない)
  detail      選んだ掲示を開き、既読に変わったら未読に戻す
  attachment  detail に加えて、添付を1つ受信する(保存しない)
  expired     セッション切れのときの応答を調べる(掲示は開かない)""",
    )
    parser.add_argument("step", choices=list(STEPS))
    step = parser.parse_args().step
    try:
        base_url = check_portal_url(
            os.environ.get("PORTAL_BASE_URL") or input("ポータルのURL(/uprx/ まで): ").strip()
        )
    except ValueError as error:
        print(f"URLが正しくありません: {error}", file=sys.stderr)
        return 2
    user_id = SecretStr(getpass("学籍番号などのログインID(表示されません): ").strip())
    password = SecretStr(getpass("パスワード(表示されません): "))
    try:
        result = run_probe(
            step,
            Terminal(),
            base_url,
            user_id,
            password,
            OUTPUT,
            clock=SystemClock(),
            transport=httpx2.AsyncHTTPTransport(trust_env=False),
        )
    except UnsafeReportError as error:
        print(f"文字を伏せきれなかったため、報告を作成しませんでした: {error}", file=sys.stderr)
        return 1
    print(f"結果: {result.problem or '完了しました'}")
    print(f"共有してよい報告: {result.report}")
    print(f"共有しないもの: {OUTPUT} のそれ以外のファイル(実際の画面が入っています)")
    return 1 if result.problem else 0


if __name__ == "__main__":
    sys.exit(main())
