"""Decides which known notice a list entry is, and whether a notice has changed. No I/O."""

import hashlib
import json
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Sequence

from notices_mcp.models import (
    Ambiguous,
    CatalogRecord,
    Certain,
    ListEntry,
    Match,
    PostingStatus,
    StoredAttachment,
    Unseen,
    VersionContent,
)


def list_key(entry: ListEntry) -> str:
    """What the list shows of a notice and what stays the same. Different notices may share it."""
    if entry.portal_id is not None:
        return _joined(entry.portal_id)
    posted_on = entry.posted_on.isoformat() if entry.posted_on else ""
    return _joined(_normalized(entry.title), posted_on, _normalized(entry.category))


def match(
    entries: Sequence[ListEntry], records: Sequence[CatalogRecord], *, complete: bool = True
) -> list[Match]:
    """Find the record of each entry. A match is certain only if nothing else could be meant.

    On an incomplete list that is never so, because a like notice could be in the hidden part.
    """
    keys = [list_key(entry) for entry in entries]
    posted_with = Counter(keys)
    known = defaultdict[str, list[CatalogRecord]](list)
    for record in records:
        known[record.list_key].append(record)
    return [
        _match(entry, tuple(known[key]), alone=complete and posted_with[key] == 1)
        for entry, key in zip(entries, keys, strict=True)
    ]


def _match(entry: ListEntry, candidates: tuple[CatalogRecord, ...], *, alone: bool) -> Match:
    if alone and not candidates:
        return Unseen(entry)
    if alone and len(candidates) == 1 and candidates[0].posting_status is PostingStatus.POSTED:
        return Certain(entry, candidates[0])
    return Ambiguous(entry, candidates)


def same_content(old: VersionContent, new: VersionContent) -> bool:
    return text_hash(old) == text_hash(new) and pair_attachments(old, new) is not None


def surely_same(old: VersionContent, new: VersionContent) -> bool:
    """Whether they are also the same if they could be two notices that look alike.

    A file whose content is known for only one of them could differ.
    """
    pairs = pair_attachments(old, new) if text_hash(old) == text_hash(new) else None
    return pairs is not None and all(bool(a.sha256) == bool(b.sha256) for a, b in pairs)


def text_hash(content: VersionContent) -> str:
    """A hash of everything but the attachments."""
    parts = (
        _normalized(content.title),
        "\n".join(line.rstrip() for line in content.body_text.strip().split("\n")),
        _normalized(content.sender),
        _normalized(content.category),
        content.period.start or "",
        content.period.end or "",
    )
    return hashlib.sha256(_joined(*parts).encode()).hexdigest()


def pair_attachments(
    old: VersionContent, new: VersionContent
) -> list[tuple[StoredAttachment, StoredAttachment]] | None:
    """Pair the same files of two versions, in any order. None if any file differs."""
    if len(old.attachments) != len(new.attachments):
        return None
    left = list(new.attachments)
    pairs: list[tuple[StoredAttachment, StoredAttachment]] = []
    for file in old.attachments:
        same = [other for other in left if _same_file(file, other)]
        if not same:
            return None
        # Prefer the file of the same name, in case several have the same content.
        chosen = max(same, key=lambda other: other.file_name == file.file_name)
        left.remove(chosen)
        pairs.append((file, chosen))
    return pairs


def _same_file(old: StoredAttachment, new: StoredAttachment) -> bool:
    if old.sha256 and new.sha256:
        return old.sha256 == new.sha256
    return (old.file_name, old.displayed_size) == (new.file_name, new.displayed_size)


def _normalized(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).split())


def _joined(*parts: str) -> str:
    return json.dumps(parts, ensure_ascii=False)
