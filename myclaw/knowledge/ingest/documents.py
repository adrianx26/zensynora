"""Read one file into a :class:`Document` (KB phase 5, 2026-10-24).

PDF (pypdf), Word (python-docx), Excel (openpyxl) are optional: without the
library the reader raises :class:`MissingDependency` with the install
command. Text, Markdown, HTML, CSV and JSON need nothing extra. Images give
a note with the file's details (dimensions only when Pillow is installed;
no OCR).
"""

from __future__ import annotations

import codecs
import csv
import io
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .model import (Budget, Document, IngestError, MAX_NOTE_CHARS, MissingDependency,
                    Section)

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 2_000_000_000   # a document larger than this is refused
MAX_TEXT_CHARS = 400_000         # text of a document read in one piece
# 2026-11-30: a larger document is read in parts of about this size instead of
# being cut at MAX_TEXT_CHARS. The parts become sections, so the number of
# notes follows the content and nothing is silently lost; the run's byte and
# time limits decide how much of a very large file is read (and the next run
# continues where this one stopped).
CHUNK_CHARS = 40_000
# 2026-11-30: the most text one document gives (a very large file is read as
# far as this, and the run's byte/time limit, allow; the rest is reported).
MAX_DOCUMENT_CHARS = 4_000_000
MAX_TABLE_ROWS = 200
MAX_TABLE_COLS = 30
# 2026-11-30: a .jsonl file is kept whole, in notes of this many records each
# (was the first 300 lines only).
JSONL_RECORDS = 500
PAGE_GROUP_CHARS = 10_000        # PDF pages are grouped into sections of about this size
# 2026-10-24 (KB phase 5, review): Word/Excel files are zip archives — their
# unpacked size is checked before parsing (a small "zip bomb" could fill the
# memory); rows, sheets and pages are capped and the time limit is checked.
MAX_OOXML_UNPACKED = 300_000_000
MAX_OOXML_PART = 120_000_000
MAX_XLSX_ROWS_COUNTED = 200_000
MAX_PDF_PAGES = 2_000


def check_ooxml(path: Path) -> None:
    """Refuse a .docx/.xlsx whose unpacked contents are unreasonably large."""
    import zipfile

    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
    except zipfile.BadZipFile as e:
        raise IngestError(f"'{path.name}' is damaged (not a valid Office file).") from e
    total = sum(i.file_size for i in infos)
    biggest = max((i.file_size for i in infos), default=0)
    if total > MAX_OOXML_UNPACKED or biggest > MAX_OOXML_PART:
        raise IngestError(f"'{path.name}' unpacks to {total // 1_000_000} MB, more than the "
                          f"{MAX_OOXML_UNPACKED // 1_000_000} MB that are read; save a smaller copy.")

TEXT_EXT = {".txt", ".text", ".log", ".rst", ".adoc", ".org", ".tex"}
MD_EXT = {".md", ".markdown", ".mdx"}
HTML_EXT = {".html", ".htm", ".xhtml"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".svg", ".heic"}
CODE_LANG = {
    ".py": "python", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "tsx", ".jsx": "jsx", ".go": "go", ".rs": "rust",
    ".java": "java", ".kt": "kotlin", ".swift": "swift", ".rb": "ruby", ".php": "php",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".hpp": "cpp", ".cs": "csharp",
    ".sh": "bash", ".bash": "bash", ".zsh": "bash", ".ps1": "powershell", ".lua": "lua",
    ".sql": "sql", ".r": "r", ".scala": "scala", ".dart": "dart", ".vue": "vue",
    ".svelte": "svelte", ".css": "css", ".scss": "scss", ".toml": "toml", ".yaml": "yaml",
    ".yml": "yaml", ".ini": "ini", ".cfg": "ini", ".xml": "xml", ".gradle": "groovy",
    ".tf": "hcl", ".proto": "protobuf", ".graphql": "graphql", ".ex": "elixir", ".exs": "elixir",
    ".zig": "zig", ".nim": "nim", ".jl": "julia", ".m": "objectivec", ".pl": "perl",
}
DOC_EXT = {".pdf", ".docx", ".xlsx", ".xlsm", ".csv", ".tsv", ".json", ".jsonl"}
SUPPORTED = TEXT_EXT | MD_EXT | HTML_EXT | IMAGE_EXT | DOC_EXT | set(CODE_LANG)
# 2026-11-30: kinds read piece by piece (they are charged as they are read, so
# a large one is read as far as the run's byte limit allows).
TEXT_LIKE = {"text", "markdown", "code", "html", "csv", "json"}
SPECIAL_NAMES = {"dockerfile": "dockerfile", "makefile": "makefile", "justfile": "makefile",
                 "procfile": "text", "gemfile": "ruby", "rakefile": "ruby", "license": "text",
                 "readme": "text", "changelog": "text", "contributing": "text", "notice": "text"}


def kind_of(path: Path) -> str:
    """The document kind of a file name ('' = not supported)."""
    ext = path.suffix.lower()
    if ext == ".pdf":
        return "pdf"
    if ext == ".docx":
        return "docx"
    if ext in (".xlsx", ".xlsm"):
        return "xlsx"
    if ext in (".csv", ".tsv"):
        return "csv"
    if ext in (".json", ".jsonl"):
        return "json"
    if ext in MD_EXT:
        return "markdown"
    if ext in HTML_EXT:
        return "html"
    if ext in IMAGE_EXT:
        return "image"
    if ext in TEXT_EXT:
        return "text"
    if ext in CODE_LANG or path.name.lower() in SPECIAL_NAMES:
        return "code"
    # 2026-11-29: PowerPoint, OpenDocument, RTF, e-books, email, subtitles,
    # media and old Office files (see .formats; each reader is optional).
    from .formats import extra_kind

    return extra_kind(path)


def _date(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d")
    except OSError:
        return ""


def read_text_file(path: Path, limit: int = MAX_TEXT_CHARS) -> str:
    """Text of a file (UTF-8, falling back to Latin-1); refuses binary files."""
    with open(path, "rb") as f:
        raw = f.read(limit * 2 + 1)
    if b"\x00" in raw[:8192]:
        raise IngestError(f"'{path.name}' is a binary file, not text.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    return text[:limit]


def iter_text_chunks(path: Path, chunk_chars: int = CHUNK_CHARS,
                     budget: Optional[Budget] = None,
                     max_chars: int = 0, skip_chars: int = 0
                     ) -> Iterator[Tuple[str, int]]:
    """Read a text file in pieces of about ``chunk_chars`` characters.

    2026-11-30: a large file is no longer cut at ``MAX_TEXT_CHARS`` — it is
    read piece by piece, so a 20 MB log or a 5 MB Markdown book is imported
    whole (bounded by the run's byte and time limits, and by ``max_chars``
    when the caller wants only the beginning). A piece ends at a paragraph or
    line break when there is one, so a note never starts mid-sentence.

    Yields ``(piece, end)``: ``end`` is the position in the file just after
    the piece, which is where the next pass continues. The offset counts the
    file's own characters, so the ``"\\n\\n"`` a caller joins the pieces with
    is not part of it — otherwise every pass would skip a few characters more
    than the last one read. The offset travels with the piece (it is not kept
    on the function), so two imports running at the same time cannot clobber
    each other's resume point.

    ``skip_chars``: characters an earlier run already read (the next run
    continues where it stopped instead of reading the same beginning again).

    Raises :class:`IngestError` for a binary file (checked on the first piece).
    """
    chunk_chars = max(1_000, int(chunk_chars))
    pending = ""
    skip = max(0, int(skip_chars))
    # 2026-11-30: ``pos`` is the file position of the start of ``pending``.
    # The offset of the next pass is ``pos`` after the last piece was taken,
    # so the newlines dropped between two pieces (part of the file) are
    # counted and a later pass starts exactly where this one stopped.
    pos = 0
    with open(path, "rb") as f:
        head = f.read(chunk_chars)
        if not head:
            return
        if b"\x00" in head[:8192]:
            raise IngestError(f"'{path.name}' is a binary file, not text.")
        try:
            head.decode("utf-8")
            encoding = "utf-8"
        except UnicodeDecodeError:
            encoding = "latin-1"
        # a multi-byte character can straddle two reads: decode incrementally
        decoder = codecs.getincrementaldecoder(encoding)("replace")
        raw: Optional[bytes] = head
        while raw:
            if budget is not None and budget.out_of_time(margin=5.0):
                return
            pending += decoder.decode(raw)
            while len(pending) >= chunk_chars:
                cut = pending.rfind("\n\n", 0, chunk_chars)
                if cut < chunk_chars // 2:
                    cut = pending.rfind("\n", 0, chunk_chars)
                if cut < chunk_chars // 2:
                    cut = chunk_chars
                # 2026-11-30: ``cut`` is at least ``chunk_chars // 2`` (or
                # ``chunk_chars``), so ``pending`` always shrinks and this loop
                # cannot spin on a file with no line break at all.
                piece, rest = pending[:cut], pending[cut:]
                stripped = rest.lstrip("\n")
                gap = len(rest) - len(stripped)
                pending = stripped
                # 2026-11-30: the dropped newlines are part of the file, so
                # they are skipped like the piece itself — otherwise a later
                # pass starts a few characters too far and loses text.
                if skip:
                    if len(piece) + gap <= skip:
                        skip -= len(piece) + gap
                        pos += len(piece) + gap
                        continue
                    if skip <= len(piece):
                        piece, skip = piece[skip:], 0
                    else:
                        skip -= len(piece) + gap
                        pos += len(piece) + gap
                        continue
                pos += len(piece) + gap
                if piece.strip():
                    yield piece, pos
                    if max_chars and len(piece) >= max_chars:
                        return
            raw = f.read(chunk_chars)
        rest = pending + decoder.decode(b"", final=True)
        if skip:
            rest = rest[skip:] if len(rest) > skip else ""
        if rest.strip():
            yield rest, pos + len(rest)


def read_document(path: Path, budget: Optional[Budget] = None, source: str = "",
                  title: str = "", resume: int = 0, discover_links: bool = False) -> Document:
    """Read a supported file into a :class:`Document`.

    ``source`` is what the notes show as the source (default: the path).
    ``resume``: characters an earlier run already read (a large text file is
    continued where that run stopped; see :attr:`Document.resume`).
    """
    from .safety import is_secret_file

    path = Path(path)
    if not path.is_file():
        raise IngestError(f"'{path}' is not a file.")
    if is_secret_file(path.name):  # 2026-10-24 (KB phase 5, review): every caller
        raise IngestError(f"'{path.name}' looks like a file with keys or passwords; it is never "
                          "imported into the knowledge base.")
    size = path.stat().st_size
    kind = kind_of(path)
    if not kind:
        raise IngestError(
            f"'{path.name}' has a format that cannot be imported ({path.suffix or 'no extension'}). "
            "Supported: PDF, Word (.docx), PowerPoint (.pptx), Excel (.xlsx), OpenDocument, RTF, "
            "EPUB/MOBI e-books, email (.eml/.mbox/.msg), subtitles, media files, text, Markdown, "
            "HTML, CSV, JSON, code files and images.")
    if size > MAX_FILE_BYTES:
        raise IngestError(f"'{path.name}' is {size // 1_000_000} MB; files over "
                          f"{MAX_FILE_BYTES // 1_000_000} MB are not imported.")
    # 2026-11-30: a text-like file is charged as it is read (see
    # ``iter_text_chunks``), so a large one is read as far as the run's byte
    # limit allows instead of being refused or silently cut. A binary reader
    # loads the whole file, so it is charged up front — as before, by the text
    # it can give (its own page/character limits bound the work).
    if budget is not None and kind not in TEXT_LIKE and not budget.take_bytes(
            min(size, MAX_TEXT_CHARS * 2)):
        raise IngestError(f"The size limit of this run ({budget.max_bytes // 1_000_000} MB) is "
                          f"reached before '{path.name}'; import it in another run.")
    doc = Document(title=title or path.stem.replace("_", " ").strip() or path.name,
                   source=source or str(path), kind=kind, size=size, date=_date(path),
                   permalink_hint=f"{kind}-{path.stem}")
    reader = {"pdf": _pdf, "docx": _docx, "xlsx": _xlsx, "csv": _csv, "json": _json,
              "markdown": _markdown, "html": _html, "image": _image, "text": _text,
              "code": _code}.get(kind)
    if reader is None:  # 2026-11-29: the extra formats (.formats)
        from .formats import read_extra

        if not read_extra(path, doc):
            raise IngestError(f"'{path.name}' has a format that cannot be imported.")
    elif kind == "pdf":
        reader(path, doc, budget, resume)  # type: ignore[operator]
    elif kind in ("docx", "xlsx"):
        reader(path, doc, budget)  # type: ignore[operator]
    elif kind in TEXT_LIKE and resume > 0:
        reader(path, doc, budget, resume)  # type: ignore[operator]
    else:
        reader(path, doc, budget)  # type: ignore[operator]
    if not title and doc.metadata.get("doc_title"):
        doc.title = str(doc.metadata.pop("doc_title"))
    if discover_links:
        from .html_text import discover_urls

        text = "\n".join([doc.summary, *[s.text for s in doc.norm_sections()]])
        doc.discovered_urls = list(dict.fromkeys(
            [*doc.discovered_urls, *doc.links, *discover_urls(text)]))
    return doc


# ── text-like ────────────────────────────────────────────────────────────────
_HEADING = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$")
_FRONTMATTER = re.compile(r"^﻿?---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


def split_markdown(text: str) -> Tuple[str, List[Section], str]:
    """``(title, sections, intro)`` of Markdown: split at '#'/'##' headings.

    Headings inside code fences are ignored; '###' stays inside its section.
    """
    text = _FRONTMATTER.sub("", text, count=1)
    title = ""
    intro: List[str] = []
    sections: List[Section] = []
    current: Optional[Section] = None
    buf: List[str] = []
    fence = False
    levels = [len(m.group(1)) for line in text.split("\n") if (m := _HEADING.match(line))]
    split_level = 2 if levels.count(1) <= 1 else 1
    for line in text.split("\n"):
        if re.match(r"^\s*(```|~~~)", line):
            fence = not fence
        m = None if fence else _HEADING.match(line)
        if m and len(m.group(1)) == 1 and not title and split_level == 2:
            title = m.group(2).strip()
            continue
        if m and len(m.group(1)) <= split_level:
            if current is None:
                intro = buf
            else:
                current.text = "\n".join(buf).strip()
                sections.append(current)
            heading = m.group(2).strip()
            current = Section(heading=heading, text="", key=heading)
            buf = []
            continue
        buf.append(line)
    if current is None:
        intro = buf
    else:
        current.text = "\n".join(buf).strip()
        sections.append(current)
    return title, sections, "\n".join(intro).strip()


def read_text_all(path: Path, budget: Optional[Budget] = None,
               max_chars: int = MAX_DOCUMENT_CHARS, skip_chars: int = 0,
               join: str = "\n\n"
               ) -> Tuple[str, bool, int]:
    """The whole text of a text-like file, read in pieces.

    Returns ``(text, more, read)``; ``more`` is True when the file was longer
    than what was read (the run's byte/time limit or ``max_chars``) and
    ``read`` is how many characters were taken (the next run continues there).
    2026-11-30: a large file is read piece by piece instead of being cut at
    ``MAX_TEXT_CHARS``, so a 5 MB Markdown book or a 20 MB log is imported
    whole. ``join`` is what the pieces are joined with: prose gets a blank
    line, CSV a line break and JSON nothing (a blank line inside a JSON string
    would make the file invalid).
    """
    parts: List[str] = []
    total = 0
    more = False
    # 2026-11-30: the offset is the file's own characters (the newlines the
    # pieces are joined with are not in the file), so the next pass starts
    # exactly where this one stopped. It comes with the piece, so a piece
    # refused by the byte limit is read next time.
    read = 0
    for piece, end in iter_text_chunks(path, CHUNK_CHARS, budget, max_chars, skip_chars):
        cost = len(piece.encode("utf-8", "replace"))
        # 2026-11-30: a piece that does not fit the run's byte limit is not
        # taken at all, so ``resume`` stays where the next run can continue.
        if budget is not None and budget.bytes_read + cost > budget.max_bytes:
            more = True
            break
        if budget is not None:
            budget.take_bytes(cost)
        parts.append(piece)
        read = end
        total += len(piece)
        if total >= max_chars:
            more = True
            break
    return join.join(parts), more, read


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _prefix_text(path: Path, chars: int) -> str:
    """The first ``chars`` characters of a file (what an earlier pass read)."""
    if chars <= 0:
        return ""
    with open(path, "rb") as f:
        raw = f.read(chars * 4 + 4)   # a UTF-8 character is at most 4 bytes
    # 2026-11-30: the read can end in the middle of a character, so a strict
    # decode is retried without the last few bytes before falling back to
    # Latin-1 (a whole-prefix Latin-1 decode would corrupt a UTF-8 file).
    for drop in range(4):
        try:
            return raw[:len(raw) - drop].decode("utf-8")[:chars]
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")[:chars]


def _mark_resume(doc: Document, more: bool, read: int, text: str = "",
                 total_bytes: int = 0, path: Optional[Path] = None,
                 skip_chars: int = 0, can_resume: bool = True) -> None:
    """Say that the rest of the file was not read, and where to continue.

    2026-11-30: also fills the coverage ledger (``unit``/``read_units``/
    ``total_units``) with the bytes of the file that were read, so the run can
    say how much of it it actually read. A file read to the end reports
    ``read_units == total_units``; a resumed pass counts the part an earlier
    pass read, so the number only grows.
    """
    doc.unit = "bytes"
    doc.total_units = max(0, int(total_bytes))
    if not more:
        doc.read_units = doc.total_units
        return
    read_bytes = len((text or "").encode("utf-8", "replace"))
    if skip_chars and path is not None:
        read_bytes += len(_prefix_text(path, skip_chars).encode("utf-8", "replace"))
    doc.read_units = min(read_bytes, doc.total_units) if doc.total_units else read_bytes
    if can_resume:
        doc.resume = read
        doc.skipped.append("the rest of the file was not read (size or time limit); "
                           "run it again to continue where this run stopped")
    else:
        # 2026-11-30: a JSON file cannot be parsed from the middle, so it is
        # read from the start each time instead of resuming at an offset.
        doc.skipped.append("the rest of the file was not read (size or time limit); a JSON "
                           "file must be read in one piece, so raise the run's size limit")
    doc.stopped = doc.stopped or "size or time limit reached"


def _markdown(path: Path, doc: Document, budget: Optional[Budget] = None,
              skip_chars: int = 0) -> None:
    text, more, read = read_text_all(path, budget, skip_chars=skip_chars)
    title, sections, intro = split_markdown(text)
    if title:
        doc.metadata["doc_title"] = title
    doc.summary = intro
    doc.sections = list(sections) or [Section(heading=doc.title, text=intro, key="text")]
    if not sections:
        doc.summary = ""
    _md_links(text, doc)
    _mark_resume(doc, more, read, text, _file_size(path), path, skip_chars)


_MD_LINK = re.compile(r"\[[^\]]*\]\((https?://[^)\s]+)\)")


def _md_links(text: str, doc: Document) -> None:
    for url in _MD_LINK.findall(text):
        if url not in doc.links:
            doc.links.append(url)


def _text(path: Path, doc: Document, budget: Optional[Budget] = None,
          skip_chars: int = 0) -> None:
    text, more, read = read_text_all(path, budget, skip_chars=skip_chars)
    doc.sections = _paragraph_sections(text, doc.title, skip_chars)
    _mark_resume(doc, more, read, text, _file_size(path), path, skip_chars)


def _paragraph_sections(text: str, title: str, offset: int = 0) -> List[Section]:
    """Plain text: one section, split later into notes by size.

    2026-11-30: a long text (a log, a book, a transcript) is split into parts
    of about ``CHUNK_CHARS`` here, each named after its first line, so every
    part gets a readable note title and the heaviest parts are kept when the
    run's room is small — instead of one huge section that is cut in the
    middle. ``offset`` is where this text starts in the file, so the keys of
    the parts stay unique when a later run continues the same file (a key
    that repeats would look like a part an earlier run already wrote).
    """
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= CHUNK_CHARS:
        return [Section(heading=title, text=text, key=f"text-{offset}")]
    sections: List[Section] = []
    rest = text
    n = 0
    while rest:
        n += 1
        if len(rest) <= CHUNK_CHARS:
            piece, rest = rest, ""
        else:
            cut = rest.rfind("\n\n", 0, CHUNK_CHARS)
            if cut < CHUNK_CHARS // 2:
                cut = rest.rfind("\n", 0, CHUNK_CHARS)
            if cut < CHUNK_CHARS // 2:
                cut = CHUNK_CHARS
            # 2026-11-30: ``cut`` is at least ``CHUNK_CHARS // 2``, so ``rest``
            # always shrinks; the guard makes that explicit (a file with no
            # line break at all must not spin here).
            cut = max(1, min(cut, len(rest)))
            piece, rest = rest[:cut], rest[cut:].lstrip("\n")
        first = next((ln.strip() for ln in piece.split("\n") if ln.strip()), "")
        heading = f"{title} — {first[:80]}" if first else f"{title} — part {n}"
        sections.append(Section(heading=heading, text=piece.strip(), key=f"part-{offset}-{n}"))
    return sections


def _code(path: Path, doc: Document, budget: Optional[Budget] = None,
          skip_chars: int = 0) -> None:
    text, more, read = read_text_all(path, budget, skip_chars=skip_chars)
    lang = CODE_LANG.get(path.suffix.lower()) or SPECIAL_NAMES.get(path.name.lower(), "")
    doc.kind = "code"
    doc.facts.append(("language", lang or "text"))
    doc.sections = [Section(heading=path.name, text=f"```{lang}\n{text.rstrip()}\n```", key=path.name)]
    _mark_resume(doc, more, read, text, _file_size(path), path, skip_chars)


def _html(path: Path, doc: Document, budget: Optional[Budget] = None,
          skip_chars: int = 0) -> None:
    from .html_text import html_to_document

    html, more, read = read_text_all(path, budget, skip_chars=skip_chars)
    html_to_document(html, doc, base_url="")
    _mark_resume(doc, more, read, html, _file_size(path), path, skip_chars)


# ── tables ───────────────────────────────────────────────────────────────────
def _cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M").replace(" 00:00", "")
    s = re.sub(r"\s+", " ", str(v)).strip()
    return s.replace("|", "\\|")[:200]


def markdown_table(rows: List[List[Any]], total_rows: Optional[int] = None) -> str:
    rows = [[_cell(c) for c in r[:MAX_TABLE_COLS]] for r in rows if any(c not in (None, "") for c in r)]
    if not rows:
        return "(empty)"
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    header, body = rows[0], rows[1:MAX_TABLE_ROWS + 1]
    lines = ["| " + " | ".join(h or f"col{i + 1}" for i, h in enumerate(header)) + " |",
             "|" + "---|" * width]
    lines += ["| " + " | ".join(r) + " |" for r in body]
    shown = len(body)
    total = total_rows if total_rows is not None else len(rows) - 1
    if total > shown:
        lines.append(f"\n({shown} of {total} rows shown)")
    return "\n".join(lines)


def _table_section(name: str, rows: List[List[Any]], total_rows: int) -> Section:
    header = [_cell(c) for c in (rows[0] if rows else [])][:MAX_TABLE_COLS]
    facts: List[Tuple[str, str]] = []
    if any(header):
        facts.append(("columns", f"{name}: " + ", ".join(h for h in header if h)))
    facts.append(("rows", f"{name}: {total_rows} rows"))
    return Section(heading=name, text=markdown_table(rows, total_rows), key=name, facts=facts)


def _rows_before(path: Path, skip_chars: int, delim: str, header: bool = True) -> int:
    """Rows an earlier pass already read (so the row numbers keep counting).

    2026-11-30: ``iter_text_chunks`` cuts at a line break, so the prefix ends
    on a row boundary; parsing it with the same delimiter counts the rows
    exactly (a quoted field may hold a line break of its own).
    """
    if skip_chars <= 0:
        return 0
    prefix = _prefix_text(path, skip_chars)
    n = sum(1 for _ in csv.reader(io.StringIO(prefix), delimiter=delim))
    return max(0, n - (1 if header else 0))


def _csv(path: Path, doc: Document, budget: Optional[Budget] = None,
         skip_chars: int = 0) -> None:
    text, more, read = read_text_all(path, budget, skip_chars=skip_chars, join="\n")
    delim = "\t" if path.suffix.lower() == ".tsv" else None
    # 2026-11-30: a resumed pass starts after the header row, so the header is
    # taken from the first line of the file instead of the chunk's first row.
    head_line = (_prefix_text(path, 8192).split("\n", 1)[0].rstrip("\r")
                 if skip_chars else "")
    if delim is None:
        try:
            delim = csv.Sniffer().sniff(text[:4096] or head_line,
                                        delimiters=",;\t|").delimiter
        except csv.Error:
            delim = ","
    header: List[Any] = []
    if head_line.strip():
        header = next(csv.reader([head_line], delimiter=delim), [])
    rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    if not skip_chars and rows:
        header, rows = rows[0], rows[1:]
    total = len(rows)
    # 2026-11-30: every row that was read is kept (was the first 200 rows), in
    # sections of MAX_TABLE_ROWS rows; the first one keeps the header row. The
    # numbering continues from the rows an earlier pass read, so a key never
    # repeats (a repeated key would look like a part already written).
    sections: List[Section] = []
    start = _rows_before(path, skip_chars, delim) + 1
    for i in range(0, total, MAX_TABLE_ROWS):
        group = rows[i:i + MAX_TABLE_ROWS]
        end = start + len(group) - 1
        sec = _table_section(doc.title, ([header] if header else []) + group, len(group))
        sec.heading = f"{doc.title} — rows {start}–{end}"
        sec.key = f"rows-{start}"
        sections.append(sec)
        start = end + 1
    if not sections:
        if more:
            # 2026-11-30: nothing was read in this pass (the first piece did
            # not fit the run's limit), so there is no section to write; the
            # next run starts at the beginning and writes them all.
            doc.sections = []
            _mark_resume(doc, more, read, text, _file_size(path), path, skip_chars)
            return
        sec = _table_section(doc.title, [header] if header else [], 0)
        sec.heading, sec.key = doc.title, f"rows-{start}"
        sections = [sec]
    if len(sections) > 1:
        doc.facts.append(("rows", f"{doc.title}: {total} rows in this part"))
    doc.sections = sections
    _mark_resume(doc, more, read, text, _file_size(path), path, skip_chars)


def _json_groups(data: Any, limit: int) -> List[Any]:
    """Split a large JSON value into groups of top-level keys (dict) or items (list).

    2026-11-30: a JSON file bigger than one note is kept whole in several
    notes instead of being cut; each group is a valid JSON value of its own.
    """
    if isinstance(data, dict):
        items: List[Any] = list(data.items())
        is_dict = True
    elif isinstance(data, list):
        items = list(data)
        is_dict = False
    else:
        return [data]

    def make(group: List[Any]) -> Any:
        return dict(group) if is_dict else list(group)

    groups: List[Any] = []
    current: List[Any] = []
    size = 2  # "{}" or "[]"
    for item in items:
        item_size = len(json.dumps(make([item]), indent=2, ensure_ascii=False, default=str))
        if current and size + item_size > limit:
            groups.append(make(current))
            current, size = [item], item_size
        else:
            current.append(item)
            size += item_size
    if current:
        groups.append(make(current))
    return groups or [data]


def _json(path: Path, doc: Document, budget: Optional[Budget] = None,
          skip_chars: int = 0) -> None:
    # 2026-11-30: the pieces of a .json file are joined with nothing, so a
    # JSON string that spans a piece boundary stays valid (a blank line would
    # break it); .jsonl records are lines, so they are joined with a newline.
    is_jsonl = path.suffix.lower() == ".jsonl"
    text, more, read = read_text_all(path, budget, skip_chars=skip_chars,
                                     join="\n" if is_jsonl else "")
    if is_jsonl:
        lines = [ln for ln in text.splitlines() if ln.strip()]
        doc.facts.append(("records", f"{len(lines)} lines"))
        # 2026-11-30: every record that was read is kept (was the first 300
        # lines), in sections of JSONL_RECORDS records. The numbering
        # continues from the records an earlier pass read, so a key never
        # repeats (a repeated key would look like a part already written).
        before = (sum(1 for ln in _prefix_text(path, skip_chars).splitlines() if ln.strip())
                  if skip_chars else 0)
        sections: List[Section] = []
        for i in range(0, len(lines), JSONL_RECORDS):
            group = lines[i:i + JSONL_RECORDS]
            start, end = before + i + 1, before + i + len(group)
            sections.append(Section(heading=f"{doc.title} — records {start}–{end}",
                                    key=f"jsonl-{start}",
                                    text="```json\n" + "\n".join(group) + "\n```"))
        doc.sections = sections or ([Section(heading=doc.title, key=f"jsonl-{before + 1}",
                                             text="```json\n\n```")] if not more else [])
        _mark_resume(doc, more, read, text, _file_size(path), path, skip_chars)
        return
    try:
        data = json.loads(text)
    except ValueError as e:
        if more:  # a large file read only in part is not broken JSON
            doc.sections = [Section(heading=doc.title, key="data",
                                    text="```json\n" + text + "\n```")]
            # 2026-11-30: JSON cannot be parsed from the middle, so the next
            # run reads it from the start instead of resuming at an offset.
            _mark_resume(doc, more, read, text, _file_size(path), path, skip_chars,
                         can_resume=False)
            return
        raise IngestError(f"'{path.name}' is not valid JSON ({e}).") from e
    if isinstance(data, dict):
        keys = list(data)[:40]
        doc.facts.append(("keys", ", ".join(str(k) for k in keys)))
    elif isinstance(data, list):
        doc.facts.append(("records", f"{len(data)} items"))
    pretty = json.dumps(data, indent=2, ensure_ascii=False, default=str)
    # 2026-11-30: the whole JSON is kept (was cut at 60 000 characters); a
    # large one becomes several notes, split at top-level keys or items.
    limit = MAX_NOTE_CHARS * 4
    if len(pretty) <= limit:
        doc.sections = [Section(heading=doc.title, key="data", text=f"```json\n{pretty}\n```")]
    else:
        groups = _json_groups(data, limit)
        doc.sections = [
            Section(heading=f"{doc.title} — part {n}", key=f"json-{n}",
                    text="```json\n"
                         + json.dumps(g, indent=2, ensure_ascii=False, default=str) + "\n```")
            for n, g in enumerate(groups, 1)]
        doc.facts.append(("parts", f"{len(groups)} parts"))
    _mark_resume(doc, more, read, text, _file_size(path), path, skip_chars,
                 can_resume=False)


# ── optional readers ─────────────────────────────────────────────────────────
def _pdf(path: Path, doc: Document, budget: Optional[Budget] = None,
         skip_chars: int = 0) -> None:
    """Read a PDF page by page, in groups of about ``PAGE_GROUP_CHARS``.

    2026-11-30: a long PDF is no longer cut at ``MAX_TEXT_CHARS``; it is read
    as far as the run's byte/time limit allows and ``doc.resume`` says which
    page the next run continues from. ``skip_chars`` is that page number (a
    PDF resumes by page, not by character).
    """
    try:
        from pypdf import PdfReader
    except ImportError as e:
        raise MissingDependency("PDF", "pypdf>=4.0") from e
    first_page = max(1, int(skip_chars or 1))
    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception as e:
                raise IngestError(f"'{path.name}' is password-protected; save an unprotected copy "
                                  "and import that.") from e
        info = reader.metadata or {}
        title = str(getattr(info, "title", "") or "").strip()
        if title and len(title) > 3:
            doc.metadata["doc_title"] = title
        author = str(getattr(info, "author", "") or "").strip()
        if author:
            doc.facts.append(("author", author))
        pages = len(reader.pages)
        doc.facts.append(("pages", str(pages)))
        # 2026-11-30: the coverage ledger of a PDF counts pages, not bytes.
        doc.unit = "pages"
        doc.total_units = pages
        doc.read_units = min(first_page - 1, pages)
        if first_page > 1:
            doc.facts.append(("continued_from_page", str(first_page)))
        sections: List[Section] = []
        buf: List[str] = []
        start = first_page
        total = 0
        last_read = first_page - 1
        for i in range(first_page, pages + 1):
            if i > MAX_PDF_PAGES or (budget is not None and budget.out_of_time(margin=10.0)):
                doc.skipped.append(f"pages {i}–{pages} not read "
                                   f"({'page limit' if i > MAX_PDF_PAGES else 'time limit'})")
                doc.stopped = "" if i > MAX_PDF_PAGES else (budget.stop_reason() if budget else "")
                doc.resume = i
                if sum(len(b) for b in buf):
                    sections.append(Section(heading=f"Pages {start}–{i - 1}",
                                            text="\n\n".join(b for b in buf if b), key=f"pages-{start}"))
                break
            try:
                text = reader.pages[i - 1].extract_text() or ""
            except Exception as e:  # one broken page must not stop the others
                doc.errors.append(f"page {i}: {e}")
                text = ""
            last_read = i
            text = re.sub(r"[ \t]+\n", "\n", text).strip()
            buf.append(text)
            total += len(text)
            if sum(len(b) for b in buf) >= PAGE_GROUP_CHARS or i == pages:
                label = f"Pages {start}–{i}" if i > start else f"Page {i}"
                body = "\n\n".join(b for b in buf if b)
                if body:
                    sections.append(Section(heading=label, text=body, key=f"pages-{start}"))
                buf, start = [], i + 1
            if total >= MAX_DOCUMENT_CHARS:
                doc.skipped.append(f"pages after {i} (text limit); run it again to continue")
                doc.stopped = doc.stopped or "text limit reached"
                doc.resume = i + 1
                break
        doc.read_units = min(last_read, pages)
    except IngestError:
        raise
    except Exception as e:
        raise IngestError(f"Could not read the PDF '{path.name}': {e}.") from e
    if not sections:
        doc.errors.append("no text found — a scanned PDF needs OCR, which is not supported")
    doc.sections = sections


def _docx(path: Path, doc: Document, budget: Optional[Budget] = None) -> None:
    try:
        import docx  # python-docx
    except ImportError as e:
        raise MissingDependency("Word (.docx)", "python-docx>=1.1") from e
    check_ooxml(path)
    try:
        d = docx.Document(str(path))
    except Exception as e:
        raise IngestError(f"Could not read the Word file '{path.name}': {e}.") from e
    props = d.core_properties
    if (props.title or "").strip():
        doc.metadata["doc_title"] = props.title.strip()
    if (props.author or "").strip():
        doc.facts.append(("author", props.author.strip()))
    sections: List[Section] = []
    intro: List[str] = []
    current: Optional[Section] = None
    buf: List[str] = []
    for block in _docx_blocks(d):
        if isinstance(block, tuple):  # (level, heading)
            level, heading = block
            if level == 0 and "doc_title" not in doc.metadata:
                doc.metadata["doc_title"] = heading
                continue
            if level <= 2:
                if current is None:
                    intro = buf
                else:
                    current.text = "\n\n".join(buf).strip()
                    sections.append(current)
                current = Section(heading=heading, text="", key=heading)
                buf = []
                continue
            buf.append("#" * min(level + 1, 6) + " " + heading)
            continue
        buf.append(block)
    if current is None:
        intro = buf
    else:
        current.text = "\n\n".join(buf).strip()
        sections.append(current)
    if sections:
        doc.summary = "\n\n".join(intro).strip()
        doc.sections = sections
    else:
        doc.sections = [Section(heading=doc.title, text="\n\n".join(intro).strip(), key="text")]


def _docx_blocks(d: Any):
    """Paragraphs (text or (level, heading)) and tables (markdown) in order."""
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    body = d.element.body
    for child in body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            p = Paragraph(child, d)
            text = p.text.strip()
            if not text:
                continue
            style = (p.style.name if p.style is not None else "") or ""
            m = re.match(r"^Heading (\d)", style)
            if style == "Title":
                yield (0, text)
            elif m:
                yield (int(m.group(1)), text)
            elif style.startswith("List"):
                yield f"* {text}"
            else:
                yield text
        elif tag == "tbl":
            t = Table(child, d)
            rows = [[c.text for c in r.cells] for r in t.rows[:MAX_TABLE_ROWS + 1]]
            yield markdown_table(rows, len(t.rows) - 1)


def _xlsx(path: Path, doc: Document, budget: Optional[Budget] = None) -> None:
    try:
        import openpyxl
    except ImportError as e:
        raise MissingDependency("Excel (.xlsx)", "openpyxl>=3.1") from e
    check_ooxml(path)
    try:
        wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    except Exception as e:
        raise IngestError(f"Could not read the Excel file '{path.name}': {e}.") from e
    try:
        sections: List[Section] = []
        names = list(wb.sheetnames)
        doc.facts.append(("sheets", ", ".join(names[:30])))
        for name in names[:30]:
            ws = wb[name]
            rows: List[List[Any]] = []
            total = -1
            more = False
            for n, row in enumerate(ws.iter_rows(values_only=True)):
                if n % 5000 == 0 and budget is not None and budget.out_of_time(margin=10.0):
                    more = True
                    break
                if not any(c not in (None, "") for c in row):
                    continue
                total += 1
                if len(rows) <= MAX_TABLE_ROWS:
                    rows.append(list(row[:MAX_TABLE_COLS]))
                if total >= MAX_XLSX_ROWS_COUNTED:
                    more = True
                    break
            if more:
                doc.skipped.append(f"sheet {name}: rows after {total} not counted (row/time limit)")
            if rows:
                sections.append(_table_section(name, rows, max(0, total)))
        doc.sections = sections
        if len(names) > 30:
            doc.skipped.append(f"{len(names) - 30} more sheets")
    finally:
        try:
            wb.close()
        except Exception:
            pass


def _image(path: Path, doc: Document, budget: Optional[Budget] = None) -> None:
    doc.kind = "image"
    info: Dict[str, str] = {"format": path.suffix.lstrip(".").upper()}
    try:
        from PIL import Image  # optional
    except ImportError:
        Image = None  # type: ignore[assignment]
    if Image is not None and path.suffix.lower() != ".svg":
        try:
            with Image.open(path) as im:
                info["dimensions"] = f"{im.width} × {im.height} px"
                info["mode"] = str(im.mode)
                if im.format:
                    info["format"] = str(im.format)
        except Exception as e:
            doc.errors.append(f"could not read the image details: {e}")
    elif path.suffix.lower() == ".svg":
        head = read_text_file(path, 4000)
        m = re.search(r'<svg[^>]*\bwidth="([\d.]+)[^"]*"[^>]*\bheight="([\d.]+)', head)
        if m:
            info["dimensions"] = f"{m.group(1)} × {m.group(2)}"
    for k, v in info.items():
        doc.facts.append((k, v))
    doc.summary = (f"Image file `{path.name}`. Only the file's details are stored (no text "
                   "recognition).")
    doc.sections = []
