"""Certify a single contiguous UTF-8 block edit without accessing the filesystem."""

from __future__ import annotations

from codecs import BOM_UTF8
from collections.abc import Iterator
from dataclasses import dataclass, field
import hashlib
import re


_NEWLINE = re.compile(rb"\r\n?|\n")


@dataclass(frozen=True)
class BlockAnchor:
    """Exact snapshot partition and source-free, display-only Hashline labels."""

    start_line: int
    end_line: int
    snapshot_sha256: str
    prefix: bytes = field(repr=False)
    segment: bytes = field(repr=False)
    suffix: bytes = field(repr=False)
    hashlines: tuple[str, ...]


def _is_utf8_text(data: bytes) -> bool:
    if b"\0" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _line_spans(data: bytes, start: int) -> Iterator[tuple[int, int, int]]:
    for ending in _NEWLINE.finditer(data, start):
        yield start, ending.start(), ending.end()
        start = ending.end()
    if start < len(data):
        yield start, len(data), len(data)


def capture_block(data: bytes, start_line: int, end_line: int) -> BlockAnchor:
    """Capture a 1-based inclusive range of physical CRLF, CR, or LF lines.

    The segment includes the selected terminators, if any, but a UTF-8 BOM
    belongs to the immutable prefix. There is no phantom line at EOF. Invalid
    bounds or non-UTF-8/NUL-containing input raise ``ValueError``.
    """
    if type(start_line) is not int or type(end_line) is not int or not 1 <= start_line <= end_line:
        raise ValueError("Block bounds must be ordered positive integers")
    if type(data) is not bytes or not _is_utf8_text(data):
        raise ValueError("Block snapshot must be UTF-8 text bytes without NUL")

    offset = len(BOM_UTF8) if data.startswith(BOM_UTF8) else 0
    start = offset
    labels: list[str] = []
    for number, (line_start, content_end, line_end) in enumerate(_line_spans(data, offset), 1):
        if number < start_line:
            continue
        if number == start_line:
            start = line_start
        digest = hashlib.blake2b(data[line_start:content_end], digest_size=1).hexdigest()
        labels.append(f"{number}:{digest}")
        if number == end_line:
            return BlockAnchor(
                start_line, end_line, hashlib.sha256(data).hexdigest(),
                data[:start], data[start:line_end], data[line_end:], tuple(labels),
            )
    raise ValueError("Block bounds exceed the physical lines of the snapshot")


def _matches_snapshot(anchor: BlockAnchor, data: bytes) -> bool:
    if type(anchor) is not BlockAnchor:
        return False
    try:
        return capture_block(data, anchor.start_line, anchor.end_line) == anchor
    except ValueError:
        return False


def _terminator(data: bytes) -> bytes:
    if data.endswith(b"\r\n"):
        return b"\r\n"
    return data[-1:] if data.endswith((b"\r", b"\n")) else b""


def _preserves_boundaries(anchor: BlockAnchor, block: bytes, after: bytes) -> bool:
    if after.startswith(BOM_UTF8) != anchor.prefix.startswith(BOM_UTF8):
        return False
    if anchor.prefix.endswith(b"\r") and (block or anchor.suffix).startswith(b"\n"):
        # A retained bare CR and an adjacent LF must not merge into CRLF.
        return False
    return not block or _terminator(block) == _terminator(anchor.segment)


def replace_block(anchor: BlockAnchor, current: bytes, replacement: str) -> bytes:
    """Assemble a candidate without mutating anything.

    Empty replacement deletes the block. Otherwise supply logical block text
    without its outer terminator: any CR or LF in the text is literal,
    including one introducing a final blank line. The helper supplies the
    captured block's terminator or retains its unterminated EOF. Stale
    snapshots, invalid text, or boundary conflicts raise ``ValueError``.
    """
    if not _matches_snapshot(anchor, current):
        raise ValueError("Block anchor does not match the current snapshot")
    if type(replacement) is not str or "\0" in replacement:
        raise ValueError("Block replacement must be text without NUL")
    try:
        block = replacement.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Block replacement must encode as UTF-8") from None
    if block:
        block += _terminator(anchor.segment)
    after = b"".join((anchor.prefix, block, anchor.suffix))
    if not _preserves_boundaries(anchor, block, after):
        raise ValueError("Block replacement would change the BOM or a retained line boundary")
    return after


def verify_block_delta(anchor: BlockAnchor, before: bytes, after: bytes) -> bool:
    """Verify the original snapshot and exact unchanged, non-overlapping surroundings.

    The new span must be valid UTF-8 text and keep the original BOM and line
    boundaries. This certifies confinement, not a change or functional success;
    the caller is responsible for path authorization and filesystem writes.
    """
    if type(after) is not bytes or not _matches_snapshot(anchor, before):
        return False
    start = len(anchor.prefix)
    end = len(after) - len(anchor.suffix)
    if end < start or not after.startswith(anchor.prefix) or not after.endswith(anchor.suffix):
        return False
    block = after[start:end]
    return _is_utf8_text(block) and _preserves_boundaries(anchor, block, after)
