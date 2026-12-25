import stat
from pathlib import Path

import httpx2
import pytest
from fake_portal import BASE_URL, PASSWORD, SHOW_ALL, USER_ID, FakeNotice, FakePortal
from portal_probe import (
    ProbeResult,
    UnsafeReportError,
    check_report,
    describe_page,
    probe_list,
    shape,
)
from pydantic import SecretStr
from support import FakeClock

NOTICES = [
    FakeNotice("marker-title 山田太郎さんの呼び出し 1234567", attachments={"marker.pdf": b"x"}),
    *(FakeNotice(f"休講のお知らせ{number}", unread=number % 2 == 0) for number in range(20)),
]


def run(portal: FakePortal, output: Path, password: str = PASSWORD) -> ProbeResult:
    return probe_list(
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
    # Three rows and the summary, for the first 15 entries and for all 21.
    assert report.count("div.alignRight") == 8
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
    notices += [FakeNotice("a0"), FakeNotice("a0", posted_on="2026/04/02")]
    portal = FakePortal(notices)
    before = [notice.unread for notice in notices]
    result = run(portal, tmp_path / "out")
    assert result.problem is None
    assert [notice.unread for notice in notices] == before
    report = result.report.read_text()
    assert "全表示: 15 of 22 shown, then 22 of 22" in report
    assert "未読: 12 in total, then 12" in report
    assert "entries that share title and date with another: 2" in report


def test_the_tab_is_opened_first_if_the_button_alone_is_not_enough(tmp_path: Path) -> None:
    portal = FakePortal([FakeNotice(f"marker{number}") for number in range(20)])
    portal.tab_change_required = True
    result = run(portal, tmp_path / "out")
    assert result.problem is None
    report = result.report.read_text()
    assert "steps: button, tab, button" in report
    assert "=== update of funcForm" in report
    assert "marker" not in report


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
