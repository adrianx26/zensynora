"""Data model of the ingestion pipeline (KB phase 5, 2026-10-24).

Every source (web page, GitHub repository, folder, PDF/DOCX/XLSX, chat
export…) is first turned into a :class:`Document`; :mod:`.notes` then writes
it as linked notes. :class:`Budget` carries the limits of one run (notes,
bytes, time) and the cancel flag, so long work stops by itself and returns
what it has done so far.
"""

from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

# Limits (defaults; every entry point takes them as arguments).
MAX_NOTES = 60            # notes written by one assimilate run
MAX_NOTE_CHARS = 12_000   # text of one note; longer sections are split
MAX_TOTAL_BYTES = 8_000_000  # text read from the source in one run
MAX_SECONDS = 120.0       # one run (agent tool); CLI / Web UI jobs allow more


class IngestError(Exception):
    """A problem with the input (bad URL, path not allowed, unknown format).

    The message is shown to the user / agent as it is, so it must say what
    is wrong and what to do.
    """


class MissingDependency(IngestError):
    """An optional reader (pypdf, python-docx, openpyxl) is not installed."""

    def __init__(self, what: str, package: str):
        self.package = package
        super().__init__(
            f"{what} support is not installed. Install it with: "
            f"{sys.executable} -m pip install '{package}' "
            f"(or pip install 'zensynora[ingest]' for PDF, Word and Excel support), "
            f"then try again.")


@dataclass
class Element:
    """One element a source gives the knowledge base, and where it came from.

    2026-11-30: an element is a date, a number, a version, an address, a name,
    a step or a timeline event. ``locator`` is the place in the source it was
    read from (a section key, a page, a row, a character offset), so every
    fact in a note can be traced back to the text that says it — the source of
    truth, not a guess. ``normalized`` is the comparable form (an ISO date, a
    lower-case name) used to merge the same element found twice.
    """
    category: str
    value: str
    locator: str = ""
    normalized: str = ""
    confidence: float = 1.0
    locators: List[str] = field(default_factory=list)  # every place it was found (bounded)

    def key(self) -> Tuple[str, str]:
        return (self.category, self.normalized or self.value.casefold())


@dataclass
class Section:
    """One part of a document: a chapter, a page range, a file of a repository."""
    heading: str
    text: str
    key: str = ""                 # stable id inside the document (file path, anchor…)
    links: List[Tuple[str, str]] = field(default_factory=list)  # (relation, key of another section)
    tags: List[str] = field(default_factory=list)
    facts: List[Tuple[str, str]] = field(default_factory=list)  # (category, text)


SectionLike = Union[Section, Tuple[str, str]]


@dataclass
class Document:
    """Content extracted from one source, ready to be written as notes."""
    title: str
    source: str                   # URL or path (shown in the notes, used for stable names)
    kind: str                     # url, github, folder, pdf, docx, xlsx, text, markdown, …
    sections: List[SectionLike] = field(default_factory=list)
    summary: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    links: List[str] = field(default_factory=list)       # outgoing URLs
    discovered_urls: List[str] = field(default_factory=list, repr=False)
    facts: List[Tuple[str, str]] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    diagram: str = ""             # Mermaid code (no fences); generated when empty
    size: int = 0                 # bytes of the source
    date: str = ""                # date of the source (modified / published), if known
    errors: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)  # files left out (secrets, binaries, limits)
    permalink_hint: str = ""      # readable start of the permalinks (e.g. "github-owner-repo")
    split_all: bool = False       # every section gets its own note (files of a repository)
    stopped: str = ""             # reading stopped early (time / size limit)
    # 2026-11-30: how far the source was read (characters of a text file, pages
    # of a PDF). A run that stopped at its byte/time limit saves it, so the
    # next run continues where this one stopped instead of reading the same
    # beginning again.
    resume: int = 0
    # 2026-11-30: how much of the source was read (coverage ledger). Real
    # numbers only: bytes for text-like files, pages for a PDF.
    unit: str = ""            # "bytes" | "pages"
    read_units: int = 0
    total_units: int = 0
    # 2026-11-30: the elements read from this source (dates, numbers, versions,
    # addresses, names, steps, timeline events) with the place they came from.
    # ``facts`` stays the (category, text) view the note writer uses.
    elements: List[Element] = field(default_factory=list)

    def coverage(self) -> float:
        """Share of the source that was read (1.0 when the size is unknown)."""
        if self.total_units <= 0:
            return 1.0
        return max(0.0, min(1.0, self.read_units / self.total_units))

    def norm_sections(self) -> List[Section]:
        """Sections as :class:`Section` objects ((heading, text) tuples accepted)."""
        out: List[Section] = []
        for s in self.sections:
            if isinstance(s, Section):
                out.append(s)
            else:
                heading, text = s
                out.append(Section(heading=str(heading), text=str(text)))
        return out


@dataclass
class NoteRef:
    permalink: str
    title: str
    action: str   # created | updated | unchanged | kept (edited by hand, left alone)


@dataclass
class IngestResult:
    """What one run did (returned by every entry point, logged as one line)."""
    base: str
    source: str
    kind: str
    notes: List[NoteRef] = field(default_factory=list)
    overview: Optional[NoteRef] = None
    diagram: str = ""
    errors: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    stopped: str = ""             # why the run stopped early ("time limit", "note limit"…)
    # 2026-11-30: where reading stopped in a large file (characters of a text
    # file, pages of a PDF); the next run continues there.
    resume: int = 0
    # 2026-11-30: how much of the source was read, so the report can say
    # "read 100 %" instead of claiming success on a partial read.
    unit: str = ""
    read_units: int = 0
    total_units: int = 0
    # 2026-11-30: what the source gave the base beyond its text.
    elements: int = 0
    entities: int = 0
    timeline: int = 0
    dropped_unsupported: int = 0
    parts: int = 1
    duration: float = 0.0
    extra: Dict[str, Any] = field(default_factory=dict)
    discovered_urls: List[str] = field(default_factory=list, repr=False)

    def coverage(self) -> float:
        """Share of the source that was read (1.0 when the size is unknown)."""
        if self.total_units <= 0:
            return 1.0
        return max(0.0, min(1.0, self.read_units / self.total_units))

    def count(self, action: str) -> int:
        return sum(1 for n in self.notes if n.action == action)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "base": self.base, "source": self.source, "kind": self.kind,
            "created": self.count("created"), "updated": self.count("updated"),
            "unchanged": self.count("unchanged"), "kept": self.count("kept"),
            "notes": [{"permalink": n.permalink, "title": n.title, "action": n.action}
                      for n in self.notes],
            "overview": ({"permalink": self.overview.permalink, "title": self.overview.title}
                         if self.overview else None),
            "diagram": self.diagram, "errors": list(self.errors),
            "skipped": list(self.skipped), "stopped": self.stopped,
            "resume": self.resume,
            "unit": self.unit, "read_units": self.read_units,
            "total_units": self.total_units, "coverage": round(self.coverage(), 4),
            "elements": self.elements, "entities": self.entities,
            "timeline": self.timeline, "dropped_unsupported": self.dropped_unsupported,
            "parts": self.parts,
            "duration": round(self.duration, 2), **self.extra,
        }


class Budget:
    """Limits of one run: notes, bytes read, time; plus a cancel flag.

    ``progress`` (optional) is called with a short text after each step (the
    Web UI job shows it).
    """

    def __init__(self, max_notes: int = MAX_NOTES, max_bytes: int = MAX_TOTAL_BYTES,
                 seconds: Optional[float] = MAX_SECONDS,
                 progress: Optional[Callable[[str], None]] = None):
        # Zero means no application-imposed note count limit.
        self.max_notes = (2**63 - 1) if int(max_notes) == 0 else max(1, int(max_notes))
        self.max_bytes = max(1, int(max_bytes))
        self.deadline = (time.monotonic() + float(seconds)) if seconds else None
        self.cancel = threading.Event()
        self.bytes_read = 0
        self.notes_written = 0
        self._progress = progress
        self.started = time.monotonic()

    def time_left(self) -> float:
        if self.deadline is None:
            return float("inf")
        return self.deadline - time.monotonic()

    def room(self) -> int:
        """Notes this run may still write (the run's limit minus what it wrote).

        2026-11-30: one budget is shared by every source of a run (a research
        run reads many pages, an import many conversations). ``max_notes`` is
        the limit of the **run**; a caller that also has a per-source limit
        takes the smaller of the two and never lowers ``max_notes`` itself —
        doing that made the second page of a run write a single note.
        """
        return max(0, int(self.max_notes) - int(self.notes_written))

    def out_of_time(self, margin: float = 0.0) -> bool:
        return self.cancel.is_set() or self.time_left() <= margin

    def stop_reason(self) -> str:
        if self.cancel.is_set():
            return "cancelled or time limit reached"
        if self.time_left() <= 0:
            return "time limit reached"
        return ""

    def take_bytes(self, n: int) -> bool:
        """Count ``n`` bytes read; False when the byte limit is used up."""
        if self.bytes_read + n > self.max_bytes:
            return False
        self.bytes_read += n
        return True

    def report(self, text: str) -> None:
        if self._progress:
            try:
                self._progress(text)
            except Exception:  # a progress display must never stop the work
                pass
