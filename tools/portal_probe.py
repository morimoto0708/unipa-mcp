"""Shows the structure of the real portal pages without showing what they say.

The Student runs this on their own machine. Raw pages stay in the output directory. The report
keeps tags, identifiers, and the shape of texts; only the report may be shared.

The probe opens no notice. It asks the list to show all entries, and compares the number of unread
notices before and after.

Like the server, the probe confirms the reminder of unanswered surveys if it appears after login.

    uv run python tools/portal_probe.py list
"""

import argparse
import asyncio
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from getpass import getpass
from itertools import groupby
from pathlib import Path

import httpx2
from bs4 import Tag
from bs4.element import NavigableString, PreformattedString
from pydantic import SecretStr

from notices_mcp.config import check_portal_url
from notices_mcp.models import CallContext, Clock, Deadline, NoticesError
from notices_mcp.pacer import Pacer, SystemClock
from notices_mcp.pages import (
    ALL_TAB,
    ListTab,
    classify,
    is_partial,
    list_tabs,
    open_all_tab,
    parse,
    partial_updates,
    show_all,
)
from notices_mcp.session import PortalPage, PortalSession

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
    "未回答アラート", "確定",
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
    html: str


class _Recorder(httpx2.AsyncBaseTransport):
    """Passes requests on and keeps the answers. Never keeps what was sent."""

    def __init__(self, inner: httpx2.AsyncBaseTransport) -> None:
        self._inner = inner
        self.answers: list[_Answer] = []

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        response = await self._inner.handle_async_request(request)
        if not isinstance(response.stream, httpx2.AsyncByteStream):
            raise TypeError("the transport must answer with an asynchronous stream")
        raw = b"".join([chunk async for chunk in response.stream])
        await response.aclose()
        copy = httpx2.Response(response.status_code, headers=response.headers, content=raw)
        media_type = response.headers.get("content-type", "").partition(";")[0]
        self.answers.append(
            _Answer(request.method, request.url.path, copy.status_code, media_type, copy.text)
        )
        return httpx2.Response(response.status_code, headers=response.headers, content=raw)

    async def aclose(self) -> None:
        await self._inner.aclose()


# --- Running -------------------------------------------------------------------------------


def probe_list(
    base_url: str,
    user_id: SecretStr,
    password: SecretStr,
    output: Path,
    *,
    clock: Clock,
    transport: httpx2.AsyncBaseTransport,
) -> ProbeResult:
    """Log in, open the top page and the notice list, and report their structure."""
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    output.chmod(0o700)
    for old in (*output.glob("list-*.html"), output / "report-list.txt"):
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
    problem, summary = asyncio.run(_open_list(session, pacer, clock))
    for number, answer in enumerate(recorder.answers, 1):
        _write_private(output / f"list-{number:02}.html", answer.html)
    report = "\n".join(_report(recorder.answers, problem, summary)) + "\n"
    host = httpx2.URL(base_url).host
    check_report(report, [user_id.get_secret_value(), password.get_secret_value(), host])
    _write_private(output / "report-list.txt", report)
    return ProbeResult(output / "report-list.txt", problem)


async def _open_list(
    session: PortalSession, pacer: Pacer, clock: Clock
) -> tuple[str | None, list[str]]:
    call = CallContext(Deadline.after(120, clock))
    summary: list[str] = []
    try:
        async with session, pacer.lane(call.deadline):
            first = await session.open_page(NOTICE_PAGE, call)
            last, steps = await _show_all(session, first, call)
            before, after = list_tabs(first), list_tabs(last)
            summary = [f"steps: {', '.join(steps) or 'none'}", *_summary(before, after, last)]
    except NoticesError as error:
        return f"{error.code}: {error}", summary
    everything = after.get(ALL_TAB, ListTab(0, None))
    if {tab: count.total for tab, count in before.items()} != {
        tab: count.total for tab, count in after.items()
    }:
        return "the number of notices, for example of unread ones, changed on the way", summary
    if everything.total is not None and everything.shown != everything.total:
        return "the list does not show all notices", summary
    return None, summary


async def _show_all(session: PortalSession, html: str, call: CallContext) -> tuple[str, list[str]]:
    """Press the button. If that is not enough, open the tab first, as a person does."""
    steps: list[str] = []
    for tab_first in (False, True):
        if (fields := show_all(html)) is None or _complete(html):
            break
        if tab_first:
            html = await session.update(html, open_all_tab(html), call)
            steps.append("tab")
            fields = show_all(html) or fields
        html = await session.update(html, fields, call)
        steps.append("button")
    return html, steps


def _complete(html: str) -> bool:
    tab = list_tabs(html).get(ALL_TAB)
    return tab is not None and tab.shown == tab.total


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
        (link.get_text(strip=True), str(link.next_sibling).strip())
        for link in parse(html).select(
            "div.ui-tabs-panels > div:nth-of-type(2) div.ui-scrollpanel dl a.ui-commandlink"
        )
    )
    shared = sum(count for count in entries.values() if count > 1)
    yield f"entries that share title and date with another: {shared}"


def _report(
    answers: Sequence[_Answer], problem: str | None, summary: Iterable[str]
) -> Iterator[str]:
    yield f"result: {problem or 'the notice list was opened'}"
    yield from summary
    for number, answer in enumerate(answers, 1):
        partial = is_partial(answer.html)
        after_login = answer.method == "POST"
        kind = "partial" if partial else classify(answer.html, after_login=after_login).value
        yield ""
        yield (
            f"=== {number}. {answer.method} {_path(answer.path)} -> {answer.status} "
            f"{answer.media_type}, {len(answer.html):,} chars, page kind: {kind}"
        )
        if not partial:
            yield from describe_page(answer.html)
            continue
        for target, content in partial_updates(answer.html):
            yield f"=== update of {_identifier(target)}"
            if "javax.faces.ViewState" not in target:
                yield from describe_page(content)


def main() -> int:
    parser = argparse.ArgumentParser(description="ポータル画面の構造を、文字を伏せて調べます。")
    parser.add_argument("step", choices=["list"], help="list: 掲示一覧まで開く(掲示は開かない)")
    parser.parse_args()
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
        result = probe_list(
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
    print(f"結果: {result.problem or '掲示一覧を開けました'}")
    print(f"共有してよい報告: {result.report}")
    print(f"共有しないもの: {OUTPUT} のそれ以外のファイル(実際の画面が入っています)")
    return 1 if result.problem else 0


if __name__ == "__main__":
    sys.exit(main())
