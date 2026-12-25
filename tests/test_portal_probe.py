import stat
from collections.abc import Sequence
from pathlib import Path

import httpx2
import pytest
from fake_portal import BASE_URL, PASSWORD, SHOW_ALL, SHOW_FILES, USER_ID, FakeNotice, FakePortal
from portal_probe import (
    ProbeResult,
    UnsafeReportError,
    check_report,
    describe_page,
    run_probe,
    shape,
)
from pydantic import SecretStr
from support import FakeClock

from notices_mcp.models import ListEntry

NOTICES = [
    FakeNotice("marker-title 山田太郎さんの呼び出し 1234567", attachments={"marker.pdf": b"x"}),
    *(FakeNotice(f"休講のお知らせ{number}", unread=number % 2 == 0) for number in range(20)),
]


class Visitor:
    """Stands in for the Student at the terminal."""

    def __init__(self, title: str = "", *answers: bool) -> None:
        self.title = title
        self.answers = list(answers)
        self.offered: list[str] = []
        self.questions: list[str] = []

    def choose(self, entries: Sequence[ListEntry]) -> ListEntry | None:
        self.offered = [entry.title for entry in entries]
        return next((entry for entry in entries if entry.title == self.title), None)

    def confirm(self, question: str) -> bool:
        self.questions.append(question)
        return self.answers.pop(0) if self.answers else False


def run(
    portal: FakePortal,
    output: Path,
    password: str = PASSWORD,
    step: str = "list",
    visitor: Visitor | None = None,
) -> ProbeResult:
    return run_probe(
        step,
        visitor or Visitor(),
        BASE_URL,
        SecretStr(USER_ID),
        SecretStr(password),
        output,
        clock=FakeClock(),
        transport=portal.transport(),
    )


def test_the_report_shows_the_structure_but_no_text_or_value(tmp_path: Path) -> None:
    result = run(FakePortal(NOTICES), tmp_path / "out")
    report = result.report.read_text()
    assert result.problem is None
    for expected in ("div.ui-scrollpanel", "input[", 'type="checkbox"', "掲示板", "rx-token"):
        assert expected in report
    for secret in ("marker", "山田", "太郎", "休講", "1234567", "portal.example"):
        assert secret not in report


def test_repeated_rows_are_summarized(tmp_path: Path) -> None:
    report = run(FakePortal(NOTICES), tmp_path / "out").report.read_text()
    # Three rows and the summary, for the list, for its opened tab, and for all entries.
    assert report.count("div.alignRight") == 12
    assert "12 more" in report
    assert "18 more" in report


def test_paths_and_differently_named_fields_are_all_shown(tmp_path: Path) -> None:
    report = run(FakePortal(NOTICES), tmp_path / "out").report.read_text()
    assert "POST /uprx/up/login.xhtml -> 200" in report
    assert 'action="/uprx/up/top.xhtml"' in report
    assert 'name="rx-loginType"' in report
    assert 'name="javax.faces.ViewState"' in report


def test_short_groups_of_rows_are_shown_in_full() -> None:
    rows = "".join(f"<tr><td>{word}</td></tr>" for word in ("件名", "差出人", "カテゴリ", "本文"))
    lines = "\n".join(describe_page(f"<table>{rows}</table>"))
    assert all(word in lines for word in ("件名", "差出人", "カテゴリ", "本文"))


def test_the_length_of_scripts_is_shown() -> None:
    lines = "\n".join(describe_page("<script>marker(1);</script>"))
    assert "<10 chars of code>" in lines
    assert "marker" not in lines


def test_a_session_id_in_a_path_is_not_shown() -> None:
    lines = "\n".join(describe_page('<form action="/a/b.xhtml;jsessionid=marker?x=marker"></form>'))
    assert 'action="/a/b.xhtml"' in lines
    assert "marker" not in lines


def test_the_probe_passes_a_survey_reminder(tmp_path: Path) -> None:
    portal = FakePortal(NOTICES)
    portal.survey_reminders = 1
    result = run(portal, tmp_path / "out")
    assert result.problem is None
    assert "marker" not in result.report.read_text()


def test_all_notices_are_shown_and_stay_unread(tmp_path: Path) -> None:
    notices = [FakeNotice(f"a{number}", unread=number % 2 == 0) for number in range(20)]
    notices += [
        FakeNotice("a0"),
        FakeNotice("a0", category="b"),
        FakeNotice("a0", posted_on="2026/04/02"),
    ]
    portal = FakePortal(notices)
    before = [notice.unread for notice in notices]
    result = run(portal, tmp_path / "out")
    assert result.problem is None
    assert [notice.unread for notice in notices] == before
    report = result.report.read_text()
    assert "全表示: 15 of 23 shown, then 23 of 23" in report
    assert "未読: 13 in total, then 13" in report
    assert "entries that share category, title, and date with another: 2" in report
    assert "=== update of funcForm" in report


def test_a_changed_number_of_unread_notices_is_a_problem(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice(f"a{number}") for number in range(20)])

    def read_one(request: httpx2.Request) -> None:
        if SHOW_ALL.encode() in request.content.replace(b"%3A", b":"):
            portal.notices[-1].unread = False

    portal.before_answer = read_one
    assert "unread" in (run(portal, tmp_path / "out").problem or "")


def test_no_notice_is_opened_or_changed(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", unread=True), FakeNotice("b", unread=False)])
    run(portal, tmp_path / "out")
    assert [notice.unread for notice in portal.notices] == [True, False]
    fields = {name for request in portal.requests for name in request.fields}
    assert not {name for name in fields if name.startswith("funcForm")}  # nothing more to show


def test_files_are_private_and_raw_pages_stay_in_the_output_directory(tmp_path: Path) -> None:
    output = tmp_path / "out"
    run(FakePortal(NOTICES), output)
    assert [path.name for path in tmp_path.iterdir()] == ["out"]
    assert stat.S_IMODE(output.stat().st_mode) == 0o700
    files = list(output.iterdir())
    assert any("marker-title" in path.read_text() for path in files if path.suffix == ".html")
    assert {stat.S_IMODE(path.stat().st_mode) for path in files} == {0o600}
    assert not any(PASSWORD in path.read_text() for path in files)


@pytest.mark.parametrize("problem", ["maintenance", "unknown page"])
def test_a_failed_run_still_reports_the_pages_it_saw(tmp_path: Path, problem: str) -> None:
    portal = FakePortal(NOTICES)
    portal.maintenance = problem == "maintenance"
    portal.unknown_page_after_login = problem == "unknown page"
    result = run(portal, tmp_path / "out")
    assert result.problem is not None
    assert "h1" in result.report.read_text()


def test_rejected_credentials_are_not_sent_again_by_the_next_run(tmp_path: Path) -> None:
    portal = FakePortal()
    portal.password = "changed-secret"
    for _ in range(2):
        assert run(portal, tmp_path / "out").problem is not None
    assert portal.login_attempts == 1
    assert run(portal, tmp_path / "out", password="changed-secret").problem is None


def test_requests_of_earlier_runs_count_toward_the_hourly_limit(tmp_path: Path) -> None:
    portal = FakePortal()
    problems = [run(portal, tmp_path / "out").problem for _ in range(60)]
    assert problems[-1] is not None
    assert len(portal.requests) == 200


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026/04/01(水) 09:00", "9999/99/99(漢) 99:99"),
        ("R8.4.1", "A9.9.9"),
        ("お知らせABC", "か漢かかAAA"),
        ("掲示板", "掲示板"),
        ("カテゴリ", "カテゴリ"),
        ("ガイダンス", "カカカカカ"),
        ("", ""),
    ],
)
def test_shapes_keep_the_pattern_of_short_texts(text: str, expected: str) -> None:
    assert shape(text) == expected


def test_long_texts_are_reduced_to_length_and_kinds() -> None:
    assert shape("本文です。" * 20) == "<100 chars: か 漢 other>"


def test_scripts_keep_their_form_without_their_strings() -> None:
    lines = "\n".join(
        describe_page(
            """<a id="funcForm:row:12:link" onclick="PrimeFaces.ab({s:'funcForm:row:12:link',
            p:'marker text',n:20261234567});" data-x="marker" href="/marker?id=9876543">x</a>
            <script>var name = 'marker';</script><!-- marker -->"""
        )
    )
    assert "PrimeFaces.ab({s:'funcForm:row:12:link'," in lines
    assert "marker" not in lines
    assert "20261234567" not in lines
    assert "9876543" not in lines


@pytest.mark.parametrize("text", ["山田太郎", "id 1234567", "Marker-User"])
def test_a_report_with_leftover_text_is_refused(text: str) -> None:
    check_report("div.ui-panel 掲示板 9999/99/99", secrets=["marker-user"])
    with pytest.raises(UnsafeReportError) as caught:
        check_report(f"div {text}", secrets=["marker-user"])
    assert text not in str(caught.value)


# --- Steps that touch a notice --------------------------------------------------------------


def _notices() -> list[FakeNotice]:
    return [
        FakeNotice("marker-read", unread=False),
        FakeNotice("marker-unread", attachments={"marker.pdf": b"marker-content" * 100}),
        *(FakeNotice(f"n{number}", unread=number % 2 == 0) for number in range(20)),
        FakeNotice("twin"),
        FakeNotice("twin"),
    ]


def _states(portal: FakePortal) -> list[bool]:
    return [notice.unread for notice in portal.notices]


def _sources(portal: FakePortal, part: str) -> list[str]:
    sources = [request.fields.get("javax.faces.source", "") for request in portal.requests]
    return [source for source in sources if part in source]


def test_the_unread_step_marks_a_read_notice_as_unread_and_back(tmp_path: Path) -> None:
    portal = FakePortal(_notices())
    before = _states(portal)
    visitor = Visitor("marker-read", True)
    result = run(portal, tmp_path / "out", step="unread", visitor=visitor)
    assert result.problem is None
    assert "marker-unread" not in visitor.offered  # only read notices are offered
    assert _states(portal) == before
    assert len(_sources(portal, ":unread:0")) == 2
    assert not _sources(portal, ":open:")
    report = result.report.read_text()
    assert "marked as unread: yes" in report
    assert "marked as read again: yes" in report
    assert "marker" not in report


def test_the_unread_step_tells_if_the_toggle_has_no_effect(tmp_path: Path) -> None:
    portal = FakePortal(_notices())
    portal.unread_toggle_works = False
    result = run(portal, tmp_path / "out", step="unread", visitor=Visitor("marker-read", True))
    assert "toggle" in (result.problem or "")
    assert len(_sources(portal, ":unread:")) == 1


@pytest.mark.parametrize("step", ["unread", "detail", "attachment"])
def test_nothing_is_touched_without_a_choice_and_a_confirmation(step: str, tmp_path: Path) -> None:
    for visitor in (Visitor("marker-read", False), Visitor("not there", True)):
        portal = FakePortal(_notices())
        before = _states(portal)
        assert run(portal, tmp_path / "out", step=step, visitor=visitor).problem == "cancelled"
        assert _states(portal) == before
        assert not _sources(portal, ":open:") + _sources(portal, ":unread:")


def test_the_detail_step_reports_the_detail_and_restores_the_unread_state(tmp_path: Path) -> None:
    portal = FakePortal(_notices())
    before = _states(portal)
    visitor = Visitor("marker-unread", True)
    result = run(portal, tmp_path / "out", step="detail", visitor=visitor)
    assert result.problem is None
    assert "twin" not in visitor.offered  # these two could be mistaken for each other
    assert _states(portal) == before
    assert len(_sources(portal, ":open:")) == 1
    report = result.report.read_text()
    assert "unread before: yes, after opening: no, after restoring: yes" in report
    assert "table.singleTable" in report
    assert "差出人" in report
    assert "marker" not in report
    assert "div.alignRight" not in report  # the list has its own step


def test_a_notice_that_stays_unread_or_was_read_is_not_toggled(tmp_path: Path) -> None:
    portal = FakePortal(_notices())
    portal.opening_marks_as_read = False
    result = run(portal, tmp_path / "out", step="detail", visitor=Visitor("marker-unread", True))
    assert result.problem is None
    assert "unread before: yes, after opening: yes" in result.report.read_text()
    portal.opening_marks_as_read = True
    result = run(portal, tmp_path / "out", step="detail", visitor=Visitor("marker-read", True))
    assert result.problem is None
    assert "unread before: no, after opening: no" in result.report.read_text()
    assert not _sources(portal, ":unread:")


def test_a_notice_that_cannot_be_restored_is_reported(tmp_path: Path) -> None:
    portal = FakePortal(_notices())
    portal.unread_toggle_works = False
    result = run(portal, tmp_path / "out", step="detail", visitor=Visitor("marker-unread", True))
    assert "now marked as read" in (result.problem or "")


def test_the_attachment_step_receives_a_file_without_keeping_it(tmp_path: Path) -> None:
    portal = FakePortal(_notices())
    before = _states(portal)
    visitor = Visitor("marker-unread", True, True)
    result = run(portal, tmp_path / "out", step="attachment", visitor=visitor)
    assert result.problem is None
    assert "marker.pdf" in visitor.questions[1]
    assert _states(portal) == before
    assert _sources(portal, "bsd00702:ch") == [SHOW_FILES]  # never the next notice
    report = result.report.read_text()
    assert "添付資料を確認" in report
    assert "file received: 1,400 bytes, announced size matches: yes" in report
    assert "disposition: filename*" in report
    assert "marker" not in report
    for file in (tmp_path / "out").iterdir():
        assert "marker-content" not in file.read_text()


def test_a_declined_or_missing_attachment_is_not_fetched(tmp_path: Path) -> None:
    portal = FakePortal(_notices())
    before = _states(portal)
    for title, answers in (("marker-unread", (True, False)), ("marker-read", (True, True))):
        visitor = Visitor(title, *answers)
        result = run(portal, tmp_path / "out", step="attachment", visitor=visitor)
        assert "attachment" in (result.problem or "")
    assert _states(portal) == before
    assert not [r for r in portal.requests if any(":appendList:" in name for name in r.fields)]


def test_another_file_can_be_chosen_instead_of_the_first(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice("a", attachments={"one.pdf": b"1", "two.pdf": b"22"})])
    visitor = Visitor("a", True, False, True)
    result = run(portal, tmp_path / "out", step="attachment", visitor=visitor)
    assert result.problem is None
    assert "two.pdf" in visitor.questions[2]
    assert "file received: 2 bytes" in result.report.read_text()


def test_a_failure_after_opening_still_restores_the_unread_state(tmp_path: Path) -> None:
    portal = FakePortal(_notices())
    before = _states(portal)

    def fail(request: httpx2.Request) -> None:
        if b"%3AappendList%3A" in request.content:
            portal.fail_next_with = httpx2.ConnectError("marker")

    portal.before_answer = fail
    visitor = Visitor("marker-unread", True, True)
    result = run(portal, tmp_path / "out", step="attachment", visitor=visitor)
    assert "portal_unavailable" in (result.problem or "")
    assert _states(portal) == before


def test_an_unconfirmed_read_state_is_reported(tmp_path: Path) -> None:
    portal = FakePortal(_notices())

    def go_down(request: httpx2.Request) -> None:
        if b"source=funcForm%3Aopen" in request.content:
            portal.before_answer = lambda _: setattr(portal, "maintenance", True)

    portal.before_answer = go_down
    result = run(portal, tmp_path / "out", step="detail", visitor=Visitor("marker-unread", True))
    assert "check it in the browser" in (result.problem or "")


def test_the_expired_step_fails_if_the_answer_is_not_recognized(tmp_path: Path) -> None:
    portal = FakePortal(_notices())

    def change(request: httpx2.Request) -> None:
        portal.maintenance = "=000" in request.headers.get("cookie", "")

    portal.before_answer = change
    result = run(portal, tmp_path / "out", step="expired")
    assert "not recognized" in (result.problem or "")


def test_the_expired_step_shows_the_answers_to_a_discarded_session(tmp_path: Path) -> None:
    portal = FakePortal(_notices())
    before = _states(portal)
    result = run(portal, tmp_path / "out", step="expired")
    assert result.problem is None
    report = result.report.read_text()
    assert "page request: recognized as expired" in report
    assert "script request: recognized as expired" in report
    assert "form[" in report
    assert portal.login_attempts == 2
    assert _states(portal) == before
