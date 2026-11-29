"""More formats for the knowledge base (2026-11-29).

The core readers live in :mod:`.documents` (PDF, Word, Excel, text, Markdown,
HTML, CSV, JSON, code, images). This module adds the formats a real research
run meets and keeps every reader **optional**: without its library the reader
raises :class:`MissingDependency` with the exact install command, so nothing
breaks on a small install.

| Format | Reader | Library |
|---|---|---|
| PowerPoint `.pptx` | slides → one section per slide (title, bullets, tables, notes) | `python-pptx` |
| OpenDocument `.odt` / `.ods` / `.odp` | text, tables, slides | `odfpy` |
| Rich Text `.rtf` | text | `striprtf` |
| E-book `.epub` | chapters → sections | `ebooklib` |
| E-book `.mobi` / `.azw3` | text (best effort) | `mobi` |
| Email `.eml` | headers, body, attachments listed | standard library |
| Email `.mbox` | one section per message | standard library |
| Email `.msg` (Outlook) | headers, body | `extract-msg` |
| Subtitles `.srt` / `.vtt` | transcript with timestamps | standard library |
| Video/audio `.mp4` `.mkv` `.mp3` … | metadata + sidecar transcript | standard library |
| Legacy Office `.doc` `.xls` `.ppt` | text where possible | `olefile` (optional) |

Every reader fills a :class:`Document` the same way the core readers do, so
the notes, links and ``source_key`` behave identically.
"""

from __future__ import annotations

import email
import email.policy
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .model import Document, IngestError, MissingDependency, Section

logger = logging.getLogger(__name__)

MAX_SLIDES = 300
MAX_EMAILS = 200
MAX_CHAPTERS = 200
MAX_SECTION_CHARS = 40_000

# ── format tables ────────────────────────────────────────────────────────────
PPTX_EXT = {".pptx", ".pptm"}
ODF_EXT = {".odt", ".ods", ".odp", ".odg"}
RTF_EXT = {".rtf"}
EPUB_EXT = {".epub"}
MOBI_EXT = {".mobi", ".azw", ".azw3"}
EML_EXT = {".eml"}
MBOX_EXT = {".mbox"}
MSG_EXT = {".msg"}
SUB_EXT = {".srt", ".vtt", ".sbv", ".ass", ".ssa"}
MEDIA_EXT = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".mp3", ".m4a", ".wav",
             ".flac", ".ogg", ".opus", ".aac", ".wma"}
LEGACY_EXT = {".doc", ".xls", ".ppt"}

EXTRA_KINDS: Dict[str, str] = {
    **{e: "pptx" for e in PPTX_EXT},
    **{e: "odf" for e in ODF_EXT},
    **{e: "rtf" for e in RTF_EXT},
    **{e: "epub" for e in EPUB_EXT},
    **{e: "mobi" for e in MOBI_EXT},
    **{e: "eml" for e in EML_EXT},
    **{e: "mbox" for e in MBOX_EXT},
    **{e: "msg" for e in MSG_EXT},
    **{e: "subtitle" for e in SUB_EXT},
    **{e: "media" for e in MEDIA_EXT},
    **{e: "legacy-office" for e in LEGACY_EXT},
}


def extra_kind(path: Path) -> str:
    """The kind of a file this module reads ('' = not one of them)."""
    return EXTRA_KINDS.get(path.suffix.lower(), "")


def _clean(text: str) -> str:
    text = re.sub(r"[ \t]+", " ", text or "")
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()[:MAX_SECTION_CHARS]


def _sections_from_blocks(blocks: List[Tuple[str, str]], fallback: str) -> List[Section]:
    """(heading, text) pairs → sections, dropping empty ones."""
    out: List[Section] = []
    for i, (heading, text) in enumerate(blocks):
        body = _clean(text)
        if not body:
            continue
        out.append(Section(heading=(heading or f"Part {i + 1}")[:120], text=body,
                           key=(heading or f"part-{i + 1}")[:80]))
    return out


# ── important elements of any source (2026-11-29) ────────────────────────────
# Every source must give the knowledge base more than its text: the dates,
# numbers, names, links, addresses and key terms a reader would note down.
# These are deterministic (no model call), so they work offline and cost
# nothing; the model still writes the summary and the links.
_URL_RX = re.compile(r"https?://[^\s<>()\[\]{}\"']+")
_EMAIL_RX = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]{2,}\b")
_DATE_RX = re.compile(
    r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}[./]\d{1,2}[./]\d{2,4}|"
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+\d{4}|"
    r"\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{4})\b", re.I)
_NUMBER_RX = re.compile(r"(?<![\w.])(?:[$€£]\s?\d[\d,.]*|\d[\d,.]*\s?(?:%|GB|MB|KB|TB|ms|s|min|h|"
                        r"kg|km|mi|px|dpi|Hz|GHz|MHz|W|V|A|°C|°F))\b")
_VERSION_RX = re.compile(r"\bv?\d+\.\d+(?:\.\d+)?(?:-[\w.]+)?\b")
_HEADING_RX = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$", re.MULTILINE)
_CODE_RX = re.compile(r"```(\w+)?\n(.*?)```", re.DOTALL)
_STEP_RX = re.compile(r"^\s*(?:\d+[.)]|[-*])\s+(.{8,200})$", re.MULTILINE)
MAX_ELEMENTS = 40
# Words that look like names but are not (sentence starts, note headings, the
# generated source line). Kept small and explicit.
_NAME_STOP = frozenset({
    "the", "this", "that", "these", "those", "source", "sources", "observations", "relations",
    "contents", "diagram", "links", "problems", "summary", "note", "notes", "part", "chapter",
    "section", "table", "figure", "image", "file", "files", "page", "pages", "example", "examples",
    "however", "therefore", "because", "when", "while", "after", "before", "then", "there",
    "here", "what", "which", "where", "who", "why", "how", "also", "but", "and", "for", "with",
    "from", "into", "over", "under", "about", "more", "most", "some", "such", "only", "just",
    "first", "second", "third", "next", "last", "other", "another", "each", "every", "all",
    "users", "user", "local", "temp", "appdata", "documents", "downloads", "desktop",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "january", "february", "march", "april", "may", "june", "july", "august", "september",
    "october", "november", "december",
})
_SOURCE_LINE_RX = re.compile(r"^\*Source:.*\*$", re.MULTILINE)


def important_elements(doc: Document) -> List[Tuple[str, str]]:
    """The facts a reader would note down from this source (category, text).

    Dates, numbers with units, versions, addresses, names, key terms, the
    structure (headings), code languages and the steps of a procedure. Bounded
    and deduplicated; never raises.
    """
    text = "\n".join([doc.summary or ""] + [s.text for s in doc.norm_sections()])
    text = _SOURCE_LINE_RX.sub("", text)   # the generated source line is metadata
    if not text.strip():
        return []
    found: List[Tuple[str, str]] = []
    seen: set = set()

    def add(category: str, value: str) -> None:
        value = re.sub(r"\s+", " ", value or "").strip(" .,;:")
        if not value or len(value) > 200:
            return
        key = (category, value.casefold())
        if key in seen or len(found) >= MAX_ELEMENTS:
            return
        seen.add(key)
        found.append((category, value))

    for m in _DATE_RX.finditer(text):
        add("date", m.group(0))
    for m in _NUMBER_RX.finditer(text):
        add("number", m.group(0))
    for m in _VERSION_RX.finditer(text):
        add("version", m.group(0))
    for m in _EMAIL_RX.finditer(text):
        add("email", m.group(0))
    for m in _URL_RX.finditer(text):
        add("url", m.group(0).rstrip(".,;:)"))
    for m in _HEADING_RX.finditer(text):
        add("section", m.group(2))
    for m in _CODE_RX.finditer(text):
        if m.group(1):
            add("code", m.group(1))
    steps = [m.group(1) for m in _STEP_RX.finditer(text)]
    if len(steps) >= 3:  # a procedure: keep its steps in order
        for i, step in enumerate(steps[:12], 1):
            add("step", f"{i}. {step}")
    # names: capitalised words in the middle of a sentence (not a sentence
    # start, not a heading, not a common word)
    for m in re.finditer(r"(?<=[a-z,;:]\s)\b([A-Z][a-z]{2,}(?:\s+[A-Z][a-z]{2,}){0,2})\b", text):
        name = m.group(1)
        if name.split()[0].casefold() in _NAME_STOP:
            continue
        add("name", name)
    return found


def apply_important_elements(doc: Document) -> None:
    """Add :func:`important_elements` to the document's facts (once)."""
    existing = {(c, t.casefold()) for c, t in doc.facts}
    for category, value in important_elements(doc):
        if (category, value.casefold()) not in existing:
            doc.facts.append((category, value))
            existing.add((category, value.casefold()))


# ── PowerPoint ───────────────────────────────────────────────────────────────
def _pptx(path: Path, doc: Document) -> None:
    try:
        from pptx import Presentation  # type: ignore
    except ImportError as e:
        raise MissingDependency("PowerPoint (.pptx)", "python-pptx") from e
    try:
        prs = Presentation(str(path))
    except Exception as e:
        raise IngestError(f"'{path.name}' could not be read as a PowerPoint file: {e}") from e
    blocks: List[Tuple[str, str]] = []
    for n, slide in enumerate(prs.slides[:MAX_SLIDES], 1):
        title, lines = "", []
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False) and shape.has_text_frame:
                text = "\n".join(p.text for p in shape.text_frame.paragraphs if p.text.strip())
                if not text.strip():
                    continue
                if not title and getattr(shape, "is_placeholder", False) and shape.placeholder_format.idx == 0:
                    title = text.strip().split("\n")[0]
                else:
                    lines.append(text.strip())
            if getattr(shape, "has_table", False) and shape.has_table:
                rows = [[c.text.strip() for c in row.cells] for row in shape.table.rows]
                if rows:
                    lines.append("\n".join("| " + " | ".join(r) + " |" for r in rows))
        notes = ""
        try:
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
                notes = slide.notes_slide.notes_text_frame.text.strip()
        except Exception:
            notes = ""
        body = "\n\n".join(lines)
        if notes:
            body += f"\n\n**Speaker notes:** {notes}"
        blocks.append((title or f"Slide {n}", body))
    doc.kind = "pptx"
    doc.facts.append(("slides", str(len(prs.slides))))
    doc.sections = _sections_from_blocks(blocks, "Slides")
    if not doc.sections:
        doc.summary = f"PowerPoint file `{path.name}` with {len(prs.slides)} slide(s) and no text."


# ── OpenDocument ─────────────────────────────────────────────────────────────
def _odf(path: Path, doc: Document) -> None:
    try:
        from odf import teletype  # type: ignore
        from odf.opendocument import load  # type: ignore
        from odf.table import Table, TableCell, TableRow  # type: ignore
        from odf.text import H, P  # type: ignore
    except ImportError as e:
        raise MissingDependency("OpenDocument (.odt/.ods/.odp)", "odfpy") from e
    try:
        odt = load(str(path))
    except Exception as e:
        raise IngestError(f"'{path.name}' could not be read as an OpenDocument file: {e}") from e
    blocks: List[Tuple[str, str]] = []
    heading, buf = "", []
    for node in odt.text.childNodes:
        name = getattr(node, "qname", (None, None))[1]
        if name == "h":
            if heading or buf:
                blocks.append((heading, "\n".join(buf)))
            heading, buf = teletype.extractText(node).strip(), []
        elif name == "p":
            text = teletype.extractText(node).strip()
            if text:
                buf.append(text)
    if heading or buf:
        blocks.append((heading, "\n".join(buf)))
    for table in odt.getElementsByType(Table):
        rows = []
        for row in table.getElementsByType(TableRow)[:200]:
            cells = [teletype.extractText(c).strip() for c in row.getElementsByType(TableCell)]
            if any(cells):
                rows.append("| " + " | ".join(cells) + " |")
        if rows:
            blocks.append((f"Table {len(blocks) + 1}", "\n".join(rows)))
    doc.kind = "odf"
    doc.sections = _sections_from_blocks(blocks, "Document")
    if not doc.sections:
        doc.summary = f"OpenDocument file `{path.name}` with no readable text."


# ── Rich Text ────────────────────────────────────────────────────────────────
def _rtf(path: Path, doc: Document) -> None:
    try:
        from striprtf.striprtf import rtf_to_text  # type: ignore
    except ImportError as e:
        raise MissingDependency("Rich Text (.rtf)", "striprtf") from e
    raw = path.read_text(encoding="latin-1", errors="replace")
    text = _clean(rtf_to_text(raw))
    doc.kind = "rtf"
    doc.sections = [Section(heading=doc.title, text=text, key="text")] if text else []


# ── E-books ──────────────────────────────────────────────────────────────────
def _epub(path: Path, doc: Document) -> None:
    try:
        import ebooklib  # type: ignore
        from ebooklib import epub  # type: ignore
    except ImportError as e:
        raise MissingDependency("EPUB e-books", "ebooklib") from e
    from .html_text import html_to_document

    try:
        book = epub.read_epub(str(path))
    except Exception as e:
        raise IngestError(f"'{path.name}' could not be read as an EPUB e-book: {e}") from e
    meta = {}
    for key in ("title", "creator", "language", "publisher", "date"):
        try:
            value = book.get_metadata("DC", key)
            if value:
                meta[key] = str(value[0][0])
        except Exception:
            continue
    if meta.get("title"):
        doc.metadata["doc_title"] = meta["title"]
    for k, v in meta.items():
        doc.facts.append((k, v))
    blocks: List[Tuple[str, str]] = []
    for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT):
        if len(blocks) >= MAX_CHAPTERS:
            break
        try:
            html = item.get_content().decode("utf-8", errors="replace")
        except Exception:
            continue
        sub = Document(title="", source="", kind="html")
        html_to_document(html, sub)
        text = "\n\n".join(s.text for s in sub.norm_sections())
        if not text.strip():
            text = sub.summary
        heading = sub.metadata.get("doc_title") or Path(item.get_name()).stem
        blocks.append((str(heading), text))
    doc.kind = "epub"
    doc.sections = _sections_from_blocks(blocks, "Book")
    if not doc.sections:
        doc.summary = f"EPUB e-book `{path.name}` with no readable text."


def _mobi(path: Path, doc: Document) -> None:
    try:
        import mobi  # type: ignore
    except ImportError as e:
        raise MissingDependency("MOBI/AZW e-books", "mobi") from e
    import tempfile

    try:
        tmpdir, filepath = mobi.extract(str(path))
    except Exception as e:
        raise IngestError(f"'{path.name}' could not be read as a MOBI e-book: {e}") from e
    try:
        extracted = Path(filepath)
        if extracted.suffix.lower() in (".epub",):
            _epub(extracted, doc)
            doc.kind = "mobi"
            return
        if extracted.suffix.lower() in (".html", ".htm", ".xhtml"):
            from .html_text import html_to_document

            html_to_document(extracted.read_text(encoding="utf-8", errors="replace"), doc)
            doc.kind = "mobi"
            return
        text = _clean(extracted.read_text(encoding="utf-8", errors="replace"))
        doc.kind = "mobi"
        doc.sections = [Section(heading=doc.title, text=text, key="text")] if text else []
    finally:
        import shutil

        shutil.rmtree(tmpdir, ignore_errors=True)


# ── Email ────────────────────────────────────────────────────────────────────
def _email_body(msg: Any) -> str:
    """The readable body of a parsed message (plain text preferred)."""
    if msg.is_multipart():
        plain, html = "", ""
        for part in msg.walk():
            ctype = part.get_content_type()
            if part.get_content_disposition() == "attachment":
                continue
            try:
                payload = part.get_content()
            except Exception:
                continue
            if ctype == "text/plain" and not plain:
                plain = str(payload)
            elif ctype == "text/html" and not html:
                html = str(payload)
        if plain.strip():
            return plain
        if html.strip():
            from .html_text import html_to_document

            sub = Document(title="", source="", kind="html")
            html_to_document(html, sub)
            return "\n\n".join(s.text for s in sub.norm_sections()) or sub.summary
        return ""
    try:
        return str(msg.get_content())
    except Exception:
        return ""


def _email_attachments(msg: Any) -> List[str]:
    out = []
    for part in msg.walk() if msg.is_multipart() else []:
        name = part.get_filename()
        if name:
            out.append(str(name)[:120])
    return out


def _email_section(msg: Any, n: int) -> Tuple[str, str]:
    subject = str(msg.get("subject") or f"Message {n}")[:120]
    lines = []
    for header in ("from", "to", "cc", "date"):
        value = msg.get(header)
        if value:
            lines.append(f"- **{header.title()}:** {str(value)[:300]}")
    body = _email_body(msg)
    attachments = _email_attachments(msg)
    if attachments:
        lines.append(f"- **Attachments:** {', '.join(attachments[:20])}")
    return subject, "\n".join(lines) + ("\n\n" + body if body.strip() else "")


def _eml(path: Path, doc: Document) -> None:
    raw = path.read_bytes()
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    heading, text = _email_section(msg, 1)
    doc.kind = "eml"
    doc.metadata["doc_title"] = heading
    doc.sections = [Section(heading=heading, text=_clean(text), key="message")] if text.strip() else []
    if not doc.sections:
        doc.summary = f"Email `{path.name}` with no readable body."


def _mbox(path: Path, doc: Document) -> None:
    import mailbox

    blocks: List[Tuple[str, str]] = []
    try:
        box = mailbox.mbox(str(path), create=False)
        for n, msg in enumerate(box, 1):
            if n > MAX_EMAILS:
                doc.errors.append(f"only the first {MAX_EMAILS} messages were read")
                break
            blocks.append(_email_section(msg, n))
    except Exception as e:
        raise IngestError(f"'{path.name}' could not be read as an mbox mailbox: {e}") from e
    doc.kind = "mbox"
    doc.facts.append(("messages", str(len(blocks))))
    doc.sections = _sections_from_blocks(blocks, "Mailbox")
    if not doc.sections:
        doc.summary = f"Mailbox `{path.name}` with no readable messages."


def _msg(path: Path, doc: Document) -> None:
    try:
        import extract_msg  # type: ignore
    except ImportError as e:
        raise MissingDependency("Outlook .msg files", "extract-msg") from e
    try:
        with extract_msg.openMsg(str(path)) as msg:
            subject = str(getattr(msg, "subject", "") or path.stem)[:120]
            lines = []
            for label, attr in (("From", "sender"), ("To", "to"), ("Date", "date")):
                value = getattr(msg, attr, None)
                if value:
                    lines.append(f"- **{label}:** {str(value)[:300]}")
            body = str(getattr(msg, "body", "") or "")
            attachments = [str(a.longFilename or a.shortFilename) for a in (getattr(msg, "attachments", []) or [])]
            if attachments:
                lines.append(f"- **Attachments:** {', '.join(attachments[:20])}")
    except Exception as e:
        raise IngestError(f"'{path.name}' could not be read as an Outlook message: {e}") from e
    doc.kind = "msg"
    doc.metadata["doc_title"] = subject
    text = "\n".join(lines) + ("\n\n" + body if body.strip() else "")
    doc.sections = [Section(heading=subject, text=_clean(text), key="message")] if text.strip() else []


# ── Subtitles / transcripts ──────────────────────────────────────────────────
_TIME = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?[.,]\d{1,3}\s*-->")


def _subtitle(path: Path, doc: Document) -> None:
    raw = path.read_text(encoding="utf-8", errors="replace")
    lines: List[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.isdigit() or _TIME.match(s) or s.upper().startswith(("WEBVTT", "NOTE")):
            continue
        s = re.sub(r"<[^>]+>", "", s)          # VTT styling
        s = re.sub(r"\{\\[^}]*\}", "", s)      # ASS/SSA overrides
        if s and (not lines or lines[-1] != s):
            lines.append(s)
    text = _clean(" ".join(lines))
    doc.kind = "subtitle"
    doc.sections = [Section(heading=doc.title, text=text, key="transcript")] if text else []
    if not doc.sections:
        doc.summary = f"Subtitle file `{path.name}` with no readable text."


# ── Video / audio ────────────────────────────────────────────────────────────
def _media(path: Path, doc: Document) -> None:
    """Metadata of a media file plus a transcript when one sits beside it."""
    doc.kind = "media"
    doc.facts.append(("format", path.suffix.lstrip(".").upper()))
    size = path.stat().st_size
    doc.facts.append(("size", f"{size / 1_048_576:.1f} MB"))
    transcript = ""
    for ext in (".srt", ".vtt", ".txt", ".transcript.txt", ".md"):
        side = path.with_suffix(ext)
        if side.is_file():
            try:
                sub = Document(title=doc.title, source=str(side), kind="subtitle")
                _subtitle(side, sub)
                transcript = "\n\n".join(s.text for s in sub.norm_sections())
                doc.facts.append(("transcript", side.name))
                break
            except Exception as e:
                doc.errors.append(f"could not read {side.name}: {e}")
    if transcript:
        doc.sections = [Section(heading="Transcript", text=transcript, key="transcript")]
    else:
        doc.summary = (f"Media file `{path.name}` ({path.suffix.lstrip('.').upper()}, "
                       f"{size / 1_048_576:.1f} MB). No transcript was found beside it; put a "
                       f"`{path.stem}.srt` or `{path.stem}.txt` next to it to keep what is said.")


# ── Legacy Office ────────────────────────────────────────────────────────────
def _legacy_office(path: Path, doc: Document) -> None:
    """`.doc` / `.xls` / `.ppt`: text where the old binary format allows it."""
    try:
        import olefile  # type: ignore
    except ImportError as e:
        raise MissingDependency(
            "old Office files (.doc/.xls/.ppt)",
            "olefile") from e
    try:
        if not olefile.isOleFile(str(path)):
            raise IngestError(f"'{path.name}' is not a valid old Office file.")
        with olefile.OleFileIO(str(path)) as ole:
            streams = ["/".join(s) for s in ole.listdir()]
            text = ""
            for name in ("WordDocument", "PowerPoint Document", "Workbook", "Book"):
                if name in streams:
                    data = ole.openstream(name).read()
                    text = _printable_runs(data)
                    break
    except IngestError:
        raise
    except Exception as e:
        raise IngestError(f"'{path.name}' could not be read: {e}") from e
    doc.kind = "legacy-office"
    doc.facts.append(("format", path.suffix.lstrip(".").upper()))
    if text.strip():
        doc.sections = [Section(heading=doc.title, text=_clean(text), key="text")]
        doc.errors.append("Old Office format: only the readable text was kept; save it as "
                          ".docx/.xlsx/.pptx for the full structure.")
    else:
        doc.summary = (f"Old Office file `{path.name}`: no readable text. Save it as "
                       ".docx/.xlsx/.pptx and import that.")


def _printable_runs(data: bytes, min_run: int = 24) -> str:
    """Long printable runs of a binary stream (best effort for old formats)."""
    out, buf = [], []
    for byte in data:
        if 32 <= byte < 127 or byte in (9, 10, 13):
            buf.append(chr(byte))
        else:
            if len(buf) >= min_run:
                out.append("".join(buf))
            buf = []
    if len(buf) >= min_run:
        out.append("".join(buf))
    return "\n".join(out)[:MAX_SECTION_CHARS]


READERS = {
    "pptx": _pptx,
    "odf": _odf,
    "rtf": _rtf,
    "epub": _epub,
    "mobi": _mobi,
    "eml": _eml,
    "mbox": _mbox,
    "msg": _msg,
    "subtitle": _subtitle,
    "media": _media,
    "legacy-office": _legacy_office,
}


def read_extra(path: Path, doc: Document) -> bool:
    """Read a file this module handles into ``doc``; False when it is not one."""
    kind = extra_kind(path)
    if not kind:
        return False
    READERS[kind](path, doc)
    return True


# ── web sources: video pages, forums, e-book pages ───────────────────────────
_VIDEO_HOSTS = {
    "youtube.com": "youtube", "youtu.be": "youtube", "m.youtube.com": "youtube",
    "tiktok.com": "tiktok", "vm.tiktok.com": "tiktok",
    "instagram.com": "instagram", "vimeo.com": "vimeo", "dailymotion.com": "dailymotion",
    "twitch.tv": "twitch", "facebook.com": "facebook", "x.com": "x", "twitter.com": "x",
}
_FORUM_HOSTS = {
    "reddit.com": "reddit", "stackoverflow.com": "stackoverflow",
    "stackexchange.com": "stackexchange", "superuser.com": "superuser",
    "serverfault.com": "serverfault", "discourse.org": "discourse",
    "news.ycombinator.com": "hackernews", "quora.com": "quora",
    "github.com": "github-discussion", "community.spiceworks.com": "spiceworks",
}


def web_source_kind(url: str) -> str:
    """What kind of web source an address is ('' = an ordinary page)."""
    from urllib.parse import urlsplit

    try:
        host = (urlsplit(url).hostname or "").casefold()
    except ValueError:
        return ""
    host = host.removeprefix("www.")
    for known, kind in _VIDEO_HOSTS.items():
        if host == known or host.endswith("." + known):
            return kind
    for known, kind in _FORUM_HOSTS.items():
        if host == known or host.endswith("." + known):
            return kind
    return ""


def video_id(url: str) -> str:
    """The video id of a YouTube/TikTok/Instagram address ('' when unknown)."""
    from urllib.parse import parse_qs, urlsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    host = (parts.hostname or "").casefold().removeprefix("www.")
    if host in ("youtu.be",):
        return parts.path.strip("/").split("/")[0][:32]
    if "youtube" in host:
        q = parse_qs(parts.query)
        if q.get("v"):
            return str(q["v"][0])[:32]
        m = re.search(r"/(?:shorts|embed|live)/([\w-]{6,32})", parts.path)
        return m.group(1) if m else ""
    m = re.search(r"/(?:video|reel|p)/([\w-]{6,32})", parts.path)
    return m.group(1) if m else ""


def youtube_transcript(url: str, languages: Tuple[str, ...] = ("en",)) -> str:
    """The published transcript of a YouTube video ('' when there is none).

    Uses ``youtube-transcript-api`` when installed; the video page itself is
    read by the normal HTML reader either way (title, description, chapters).
    """
    vid = video_id(url)
    if not vid:
        return ""
    try:
        from youtube_transcript_api import YouTubeTranscriptApi  # type: ignore
    except ImportError:
        return ""
    try:
        api = YouTubeTranscriptApi()
        fetched = api.fetch(vid, languages=list(languages))
        lines = [str(getattr(s, "text", "") or "") for s in fetched]
    except Exception as e:  # no transcript, private video, rate limit
        logger.info("No transcript for %s: %s", url, e)
        return ""
    return _clean(" ".join(line for line in lines if line))


def enrich_web_document(doc: Document, url: str) -> None:
    """Add what a video/forum page needs beyond its HTML (2026-11-29).

    * a video page gets its transcript as a section (when one is published);
    * the source kind is recorded as a fact, so the notes say what they are.
    """
    kind = web_source_kind(url)
    if not kind:
        return
    doc.facts.append(("source_type", kind))
    if kind in ("youtube", "vimeo", "dailymotion"):
        transcript = youtube_transcript(url) if kind == "youtube" else ""
        if transcript:
            doc.sections.append(Section(heading="Transcript", text=transcript, key="transcript"))
            doc.facts.append(("transcript", "published"))
        else:
            doc.errors.append(
                "No transcript was available for this video; the page's title and description "
                "were kept. Install `youtube-transcript-api` for YouTube transcripts.")
