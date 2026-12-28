from dataclasses import replace
from datetime import date, datetime
from itertools import combinations_with_replacement, permutations, product

from notices_mcp.matching import list_key, match, pair_attachments, same_content, text_hash
from notices_mcp.models import (
    JST,
    Ambiguous,
    AttachmentStatus,
    CatalogRecord,
    Certain,
    ListEntry,
    Period,
    PostingStatus,
    StoredAttachment,
    Unseen,
    VersionContent,
)

NOW = datetime(2026, 4, 1, 7, 0, tzinfo=JST)


def entry(title: str = "休講", category: str = "授業", day: int = 1, row: int = 0) -> ListEntry:
    return ListEntry(
        title=title,
        category=category,
        unread=True,
        attention=False,
        posted_on=date(2026, 4, day),
        portal_id=None,
        open_fields={"source": f"row:{row}"},
        unread_fields={},
    )


def record(
    number: int, of: ListEntry, status: PostingStatus = PostingStatus.POSTED
) -> CatalogRecord:
    return CatalogRecord(
        id=f"n-{number}",
        list_key=list_key(of),
        title=of.title,
        posted_on=of.posted_on,
        attention=False,
        unread=True,
        posting_status=status,
        first_seen_at=NOW,
        last_seen_at=NOW,
        latest_version=1,
        content_fetched_at=NOW,
    )


def test_one_entry_and_one_posted_record_with_the_same_key_belong_together() -> None:
    old, new = entry("休講  のお知らせ"), entry("休講 のお知らせ", row=5)
    other = entry("補講")
    known = record(1, old)
    assert match([new, other], [known]) == [Certain(new, known), Unseen(other)]


def test_title_category_and_date_all_belong_to_the_key() -> None:
    known = record(1, entry())
    for other in (entry("別"), entry(category="別"), entry(day=2)):
        assert match([other], [known]) == [Unseen(other)]
    assert list_key(entry("a", "b c")) != list_key(entry("a b", "c"))


def test_every_other_shared_key_is_ambiguous() -> None:
    one, two = entry(row=0), entry(row=1)
    first, second = record(1, one), record(2, one)
    assert match([one, two], [first]) == [Ambiguous(one, (first,)), Ambiguous(two, (first,))]
    assert match([one], [first, second]) == [Ambiguous(one, (first, second))]
    # Two new notices cannot be told apart either, so none of them gets a permanent identifier.
    assert match([one, two], []) == [Ambiguous(one, ()), Ambiguous(two, ())]


def test_a_notice_that_reappears_or_was_unconfirmed_is_ambiguous() -> None:
    for status in (PostingStatus.REMOVED, PostingStatus.UNCONFIRMED):
        known = record(1, entry(), status)
        assert match([entry()], [known]) == [Ambiguous(entry(), (known,))]


def attachment(
    name: str = "a.pdf", sha256: str | None = "1", size: str | None = "57KB"
) -> StoredAttachment:
    return StoredAttachment(
        id=f"a-{name}-{sha256}",
        file_name=name,
        media_type="application/pdf",
        size=None,
        displayed_size=size,
        sha256=sha256,
        status=AttachmentStatus.ARCHIVED if sha256 else AttachmentStatus.FAILED,
    )


CONTENT = VersionContent(
    title="休講",
    body_text="一\n\n二",
    sender="学務部",
    category="授業",
    period=Period("2026/04/01", None),
    attachments=(attachment(), attachment("b.pdf", "2")),
)


def test_order_identifiers_and_spaces_do_not_count_as_a_change() -> None:
    same = replace(
        CONTENT,
        title=" 休講 ",
        body_text="一 \n\n二\n",
        attachments=tuple(replace(a, id="other") for a in reversed(CONTENT.attachments)),
    )
    assert same_content(CONTENT, same)
    assert text_hash(CONTENT) == text_hash(same)


def test_every_part_of_the_text_counts() -> None:
    for changed in (
        replace(CONTENT, title="補講"),
        replace(CONTENT, body_text="一\n二"),
        replace(CONTENT, sender="別"),
        replace(CONTENT, category="別"),
        replace(CONTENT, period=Period(None, "2026/04/01")),
    ):
        assert not same_content(CONTENT, changed)


def test_a_changed_attachment_is_an_update_even_if_the_text_is_the_same() -> None:
    for files in (
        (attachment(sha256="9"), attachment("b.pdf", "2")),
        (attachment(),),
        (attachment(), attachment()),
        (*CONTENT.attachments, attachment("c.pdf", "3")),
    ):
        assert not same_content(CONTENT, replace(CONTENT, attachments=files))


def test_files_without_a_hash_do_not_take_the_partner_of_another_one() -> None:
    unknown, known, changed = (attachment(sha256=each) for each in (None, "1", "2"))
    renamed = attachment("b.pdf", "1")
    for old, new in (
        ((unknown, known), (known, changed)),
        ((unknown, known), (unknown, changed)),
        ((known, attachment(sha256="3")), (renamed, unknown)),
    ):
        for files in (new, new[::-1]):
            assert same_content(
                replace(CONTENT, attachments=old), replace(CONTENT, attachments=files)
            )


def test_files_are_paired_whenever_that_is_possible() -> None:
    kinds = [attachment(name, each) for name in ("a.pdf", "b.pdf") for each in (None, "1", "2")]

    def fit(old: StoredAttachment, new: StoredAttachment) -> bool:
        if old.sha256 and new.sha256:
            return old.sha256 == new.sha256
        return old.file_name == new.file_name

    for old in combinations_with_replacement(kinds, 3):
        for new in product(kinds, repeat=3):
            possible = any(
                all(fit(*pair) for pair in zip(old, order, strict=True))
                for order in permutations(new)
            )
            pairs = pair_attachments(
                replace(CONTENT, attachments=old), replace(CONTENT, attachments=new)
            )
            assert (pairs is not None) == possible, (old, new)


def test_a_file_that_is_missing_does_not_take_the_like_one_of_another_name() -> None:
    x, y, lost = attachment("x", "1"), attachment("y", "1"), attachment("x", None)
    old, new = (replace(CONTENT, attachments=files) for files in ((x, y), (lost, y)))
    assert pair_attachments(old, new) == [(x, lost), (y, y)]


def test_without_a_hash_the_displayed_name_and_size_decide() -> None:
    old = replace(CONTENT, attachments=(attachment(sha256=None),))
    assert same_content(old, replace(CONTENT, attachments=(attachment(sha256="7"),)))
    assert same_content(replace(CONTENT, attachments=(attachment(),)), old)
    for other in (attachment("c.pdf"), attachment(size="58KB")):
        assert not same_content(old, replace(CONTENT, attachments=(other,)))
