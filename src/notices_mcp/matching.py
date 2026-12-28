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
    return same_files(old, new) is not None


def same_files(
    old: VersionContent, new: VersionContent
) -> list[tuple[StoredAttachment, StoredAttachment]] | None:
    """The pairs of files if the content is the same, or else None."""
    return pair_attachments(old, new) if text_hash(old) == text_hash(new) else None


def surely_same(old: VersionContent, new: VersionContent) -> bool:
    """Whether they are also the same if they could be two notices that look alike.

    A file whose content is known for only one of them could differ.
    """
    pairs = same_files(old, new)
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
    pairs: dict[int, StoredAttachment] = {}  # by the position of the new file

    def place(file: StoredAttachment, asked: set[int]) -> bool:
        """Find a partner; if it is taken, the other file has to find another one."""

        def closeness(position: int) -> tuple[bool, bool]:
            other = new.attachments[position]
            return other.sha256 == file.sha256, other.file_name == file.file_name

        for position in sorted(range(len(new.attachments)), key=closeness, reverse=True):
            if position in asked or not _same_file(file, new.attachments[position]):
                continue
            asked.add(position)
            if position not in pairs or place(pairs[position], asked):
                pairs[position] = file
                return True
        return False

    if not all(place(file, set()) for file in old.attachments):
        return None
    return [(file, new.attachments[position]) for position, file in sorted(pairs.items())]


def _same_file(old: StoredAttachment, new: StoredAttachment) -> bool:
    if old.sha256 and new.sha256:
        return old.sha256 == new.sha256
    return (old.file_name, old.displayed_size) == (new.file_name, new.displayed_size)


def _normalized(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).split())


def _joined(*parts: str) -> str:
    return json.dumps(parts, ensure_ascii=False)
