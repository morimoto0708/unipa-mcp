"""Fills an empty archive with invented notices, to check clients without the portal.

    docker compose run --rm -T --entrypoint python uniparx-mcp - /data < tools/dummy_archive.py

README.md has the whole procedure. Every attachment contains a word of its own, which is new each
time and stands nowhere else. It is only printed here, so an agent that names it has read the file.
"""

import argparse
import asyncio
import os
import secrets
import sys
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from notices_mcp.archive import Archive, StoredBlob, VersionDraft, new_attachment_id
from notices_mcp.first_start import leave_root
from notices_mcp.models import (
    AttachmentStatus,
    Clock,
    ListEntry,
    Period,
    StoredAttachment,
    Unseen,
    VersionContent,
)
from notices_mcp.pacer import SystemClock

_INTRODUCTION = "これは動作確認用に作った架空の掲示です。大学からのお知らせではありません。"
_NOTICES = {  # title: the text of each version
    "【確認用】本文だけの掲示": ["添付ファイルはありません。"],
    "【確認用】更新された掲示": ["教室は101です。", "教室は202に変わりました。"],
    "【確認用】PDFつきの掲示": ["各PDFには、確認用の合言葉が1つずつ書かれています。"],
    "【確認用】テキストつきの掲示": ["ファイルに合言葉が書かれています。"],
}
_FILES = {  # title: names and sizes of its files; the largest is over MAX_BINARY_BYTES
    "【確認用】PDFつきの掲示": {
        "確認用_10KB.pdf": 10_000,
        "確認用_500KB.pdf": 500_000,
        "確認用_2MB.pdf": 2_000_000,
        "確認用_4.9MB.pdf": 4_900_000,
        "確認用_6MB.pdf": 6_000_000,
    },
    "【確認用】テキストつきの掲示": {"確認用.txt": 0},
}


@dataclass(frozen=True, slots=True)
class DummyFile:
    name: str
    size: int
    word: str


@dataclass(frozen=True, slots=True)
class _Content:
    data: bytes
    media_type: str

    @property
    def size(self) -> int:
        return len(self.data)

    async def chunks(self) -> AsyncIterator[bytes]:
        yield self.data


async def create(directory: Path, clock: Clock) -> list[DummyFile]:
    """Write the notices into an empty directory and tell which word each file contains."""
    files: list[DummyFile] = []
    today = clock.now().date()
    entries = [
        ListEntry(
            title=title,
            category="お知らせ",
            unread=True,
            attention=False,
            posted_on=today - timedelta(days=number),
            portal_id=None,
            open_fields={},
            unread_fields={},
        )
        for number, title in enumerate(_NOTICES)
    ]
    with Archive(directory, clock) as archive:
        found = [Unseen(entry) for entry in entries]
        for record in archive.apply_list(found, complete=True, at=clock.now()):
            assert record  # noqa: S101 - every entry is a new notice
            attachments: list[StoredAttachment] = []
            for name, size in _FILES.get(record.title, {}).items():
                word = f"WORD-{secrets.token_hex(4).upper()}"
                attachments.append(await _store(archive, name, word, size))
                files.append(DummyFile(name, attachments[-1].size or 0, word))
            for text in _NOTICES[record.title]:
                content = VersionContent(
                    title=record.title,
                    body_text=f"{_INTRODUCTION}\n\n{text}",
                    sender="動作確認",
                    category="お知らせ",
                    period=Period(None, None),
                    attachments=tuple(attachments),
                )
                archive.save_version(record.id, VersionDraft(content, "", True, clock.now()))
    return files


async def _store(archive: Archive, name: str, word: str, size: int) -> StoredAttachment:
    if name.endswith(".pdf"):
        content = _Content(_pdf(word, size), "application/pdf")
    else:
        content = _Content(f"合言葉: {word}\n".encode(), "text/plain")
    blob = await archive.store_blob(content)
    if not isinstance(blob, StoredBlob):
        raise OSError("there is not enough space")
    return StoredAttachment(
        id=new_attachment_id(),
        file_name=name,
        media_type=content.media_type,
        size=blob.size,
        displayed_size=f"{blob.size // 1000}KB",
        sha256=blob.sha256,
        status=AttachmentStatus.ARCHIVED,
    )


def _pdf(word: str, size: int) -> bytes:
    """One page with the word. A stream that nothing refers to fills the file up to its size."""
    page = f"BT /F1 24 Tf 72 720 Td (Check word: {word}) Tj ET".encode()

    def build(filling: bytes) -> bytes:
        objects = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R"
            b" /Resources << /Font << /F1 5 0 R >> >> >>",
            _stream(page),
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            _stream(filling),
        ]
        content, offsets = b"%PDF-1.4\n", list[int]()
        for number, each in enumerate(objects, 1):
            offsets.append(len(content))
            content += b"%d 0 obj\n%s\nendobj\n" % (number, each)
        table = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
        count = len(objects) + 1
        return content + (
            b"xref\n0 %d\n0000000000 65535 f \n%strailer\n<< /Size %d /Root 1 0 R >>\n"
            b"startxref\n%d\n%%%%EOF\n" % (count, table, count, len(content))
        )

    # Hexadecimal digits cannot look like the end of the stream.
    return build(os.urandom((size - len(build(b""))) // 2).hex().encode())


def _stream(content: bytes) -> bytes:
    return b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content)


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dummy_archive", description=__doc__)
    parser.add_argument("directory", type=Path, help="an empty directory for the archive")
    directory: Path = parser.parse_args(arguments).directory
    try:
        leave_root([directory])  # a container starts as root, but the archive is not for root
        if any(directory.iterdir()):
            print("the directory must be empty; nothing was changed", file=sys.stderr)
            return 1
        files = asyncio.run(create(directory, SystemClock()))
    except OSError as error:
        print(f"the archive cannot be written: {type(error).__name__}", file=sys.stderr)
        return 1
    print("The archive is ready. Words in the attachments (do not show them to the agent):")
    for file in files:
        print(f"{file.word}  {file.size:>9,} bytes  {file.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
