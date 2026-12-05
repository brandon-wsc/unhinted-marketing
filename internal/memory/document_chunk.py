"""Structure-aware chunking of parsed document blocks (ADR 0047 §4).

A chunk never spans two headings or a table boundary. The budget bounds the
embed input ``"[heading_path] " + text`` in ``counter`` units — ``counter``
defaults to ``len`` as the char fallback for the embedder tokenizer.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from internal.memory.document_parse import DocumentBlock
from internal.memory.models import DocumentChunk

# Sentence ends: full/half-width 。！？；!?; runs, Latin "." before whitespace,
# line breaks, and emoji runs (HK copy often breaks on emoji/space).
_SEPARATOR_RE = re.compile(
    r"[。！？；!?;\n]+"
    r"|[.?](?=\s)"
    r"|[\U0001f300-\U0001faff☀-➿]+"
)


_CJK_FLOOR = 0x2E80


def mixed_text_units(text: str) -> int:
    """Weighted length for the §4 ~80–110 budget, which is sized for CJK
    density: CJK/fullwidth/emoji chars (≥U+2E80) count 1 unit, lighter chars
    0.4 — Latin prose reaches a comparable semantic size (~275 chars) instead
    of fragmenting every sentence at 110 chars."""
    return math.ceil(sum(1.0 if ord(c) >= _CJK_FLOOR else 0.4 for c in text))


@dataclass
class ChunkConfig:
    budget: int = 110
    max_chunks: int = 150
    overlap_sentences: int = 1
    counter: Callable[[str], int] | None = None


@dataclass
class Chunk:
    index: int
    text: str
    kind: str  # "text" | "table"
    heading_path: str = ""
    page_start: int | None = None
    page_end: int | None = None


@dataclass
class ChunkResult:
    chunks: list[Chunk] = field(default_factory=list)
    truncated: bool = False


def embed_text_for(chunk: Chunk | DocumentChunk) -> str:
    if chunk.heading_path:
        return f"[{chunk.heading_path}] {chunk.text}"
    return chunk.text


def _sentence_pieces(text: str) -> list[str]:
    """Split text at sentence separators; separators stay with the sentence.

    Whitespace-only fragments fold into the next piece so spacing survives.
    """
    raw: list[str] = []
    start = 0
    for match in _SEPARATOR_RE.finditer(text):
        raw.append(text[start : match.end()])
        start = match.end()
    raw.append(text[start:])

    pieces: list[str] = []
    pending = ""
    for piece in raw:
        if piece.strip():
            pieces.append(pending + piece)
            pending = ""
        else:
            pending += piece
    if pending and pieces:
        pieces[-1] += pending
    return pieces


def _budget_cut(rest: str, allowed: int, counter: Callable[[str], int]) -> int:
    cut = 0
    for i in range(len(rest)):
        if counter(rest[: i + 1]) > allowed:
            break
        cut = i + 1
    if cut <= 0:
        cut = 1  # defensive: always make progress
    snap = rest[:cut].rfind(" ")
    if snap >= cut // 2:
        cut = snap + 1
    return cut


def _char_slices(text: str, allowed: int, counter: Callable[[str], int]) -> list[str]:
    """Split oversized text within the budget, snapping the cut back to the
    last word boundary when one falls in the second half of the window —
    Latin prose must not lose half a word at every slice. Space-free text
    (CJK) falls through to the plain char cut as before."""
    text = text.strip()
    slices: list[str] = []
    rest = text
    while counter(rest) > allowed:
        cut = _budget_cut(rest, allowed, counter)
        slices.append(rest[:cut])
        rest = rest[cut:].lstrip()
    if rest.strip():
        slices.append(rest)
    return [s for s in slices if s.strip()]


def _split_sentence_pieces(
    text: str, allowed: int, counter: Callable[[str], int]
) -> tuple[list[str], list[bool]]:
    pieces: list[str] = []
    complete: list[bool] = []
    for piece in _sentence_pieces(text):
        if counter(piece.strip()) <= allowed:
            pieces.append(piece)
            complete.append(True)
        else:
            for fragment in _char_slices(piece, allowed, counter):
                pieces.append(fragment)
                complete.append(False)
    return pieces, complete


def _next_overlap(
    pieces: list[str],
    complete: list[bool],
    start: int,
    index: int,
    overlap_sentences: int,
) -> str | None:
    if overlap_sentences > 0 and index < len(pieces) and complete[index - 1]:
        emitted = pieces[start:index]
        return "".join(emitted[-overlap_sentences:])
    return None


def _pack_paragraph_chunks(
    pieces: list[str],
    complete: list[bool],
    allowed: int,
    counter: Callable[[str], int],
    overlap_sentences: int,
) -> list[str]:
    chunk_texts: list[str] = []
    carry: str | None = None
    index = 0
    while index < len(pieces):
        parts: list[str] = []
        used = 0
        if carry is not None and counter(carry + pieces[index]) <= allowed:
            parts.append(carry)
            used += counter(carry)
        carry = None
        start = index
        while index < len(pieces) and used + counter(pieces[index]) <= allowed:
            parts.append(pieces[index])
            used += counter(pieces[index])
            index += 1
        if index == start:  # defensive: always make progress
            parts.append(pieces[index])
            index += 1
        text_out = "".join(parts).strip()
        if text_out:
            chunk_texts.append(text_out)
        carry = _next_overlap(pieces, complete, start, index, overlap_sentences)
    return chunk_texts


def _paragraph_chunk_texts(
    text: str,
    allowed: int,
    counter: Callable[[str], int],
    overlap_sentences: int,
) -> list[str]:
    """Pack sentences greedily; overlap carries previous sentence(s) forward.

    Carry is sentence-aligned only, never a char slice, and is dropped when it
    leaves no room for new text within the budget.
    """
    pieces, complete = _split_sentence_pieces(text, allowed, counter)
    return _pack_paragraph_chunks(pieces, complete, allowed, counter, overlap_sentences)


def _row_group_chunks(
    header_line: str,
    row_lines: list[str],
    allowed: int,
    counter: Callable[[str], int],
) -> list[str]:
    chunks: list[str] = []
    current = [header_line]
    used = counter(header_line)
    for line in row_lines:
        cost = counter(line) + 1  # +1 approximates the joining newline
        if current[1:] and used + cost > allowed:
            chunks.append("\n".join(current))
            current = [header_line]
            used = counter(header_line)
        if used + cost > allowed:
            # A lone row bigger than the budget can't ride whole — the
            # embedder truncates it. Bounded continuations repeat the header.
            limit = max(1, allowed - used - 1)
            chunks.extend(
                header_line + "\n" + piece for piece in _char_slices(line, limit, counter)
            )
            continue
        current.append(line)
        used += cost
    chunks.append("\n".join(current))
    return [c for c in chunks if c.strip()]


def _table_chunk_texts(
    block: DocumentBlock, allowed: int, counter: Callable[[str], int]
) -> list[str]:
    """Keep a table atomic within budget, else split by row group.

    Every row-group chunk repeats the header row. No overlap in or out.
    """
    if not block.rows:
        return _paragraph_chunk_texts(block.text, allowed, counter, overlap_sentences=0)
    lines = ["| " + " | ".join(row) + " |" for row in block.rows]
    if counter("\n".join(lines)) <= allowed:
        return ["\n".join(lines)]

    header_line, row_lines = lines[0], lines[1:]
    if not row_lines:
        return ["\n".join(lines)]
    return _row_group_chunks(header_line, row_lines, allowed, counter)


def _heading_path_update(stack: list[tuple[int, str]], block: DocumentBlock) -> str:
    level = block.level or 1
    while stack and stack[-1][0] >= level:
        stack.pop()
    stack.append((level, block.text))
    return " > ".join(title for _, title in stack)


@dataclass
class _ChunkEmit:
    chunks: list[Chunk]
    max_chunks: int


def _emit_chunk(
    ctx: _ChunkEmit, text: str, kind: str, block: DocumentBlock, path: str
) -> bool:
    if len(ctx.chunks) >= ctx.max_chunks:
        return False
    ctx.chunks.append(
        Chunk(
            index=len(ctx.chunks),
            text=text,
            kind=kind,
            heading_path=path,
            page_start=block.page,
            page_end=block.page,
        )
    )
    return True


def _texts_for_block(
    block: DocumentBlock,
    path: str,
    budget: int,
    counter: Callable[[str], int],
    overlap_sentences: int,
) -> tuple[list[str], str]:
    prefix = f"[{path}] " if path else ""
    allowed = max(1, budget - counter(prefix))
    if block.kind == "table":
        return _table_chunk_texts(block, allowed, counter), "table"
    return (
        _paragraph_chunk_texts(block.text, allowed, counter, overlap_sentences),
        "text",
    )


def chunk_blocks(blocks: Sequence[DocumentBlock], config: ChunkConfig | None = None) -> ChunkResult:
    config = config or ChunkConfig()
    counter = config.counter or mixed_text_units
    chunks: list[Chunk] = []
    truncated = False
    stack: list[tuple[int, str]] = []
    path = ""
    ctx = _ChunkEmit(chunks, config.max_chunks)

    for block in blocks:
        if block.kind == "heading":
            path = _heading_path_update(stack, block)
            continue
        texts, kind = _texts_for_block(
            block, path, config.budget, counter, config.overlap_sentences
        )
        for text_out in texts:
            if not _emit_chunk(ctx, text_out, kind, block, path):
                truncated = True
                break
        if truncated:
            break

    return ChunkResult(chunks=chunks, truncated=truncated)
