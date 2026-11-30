"""Timeline of a source: what happened, when, and where it says so (2026-11-30).

A date on its own is a weak fact ("2026-11-05" says nothing). A date with the
sentence it appears in is an event a reader can use, and a list of them in
order is a timeline. This module builds that from the text that was read —
deterministically, with no model call, so it works offline and cannot invent
anything: an entry exists only when a real date and a real sentence are both
in the source.

Only dates that normalise to a real calendar date become entries (a bare year
or a version number does not), and every entry keeps the locator of the text
it came from, so the note can be checked against the source.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional

from .model import Document, Section

MAX_TIMELINE = 200          # entries kept per source
MAX_EVENT_CHARS = 240       # one event line
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n{2,}")
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass
class TimelineEntry:
    """One dated event of a source."""
    date: str                 # ISO ``YYYY-MM-DD``
    event: str                # the sentence the date appears in
    locator: str = ""         # ``section-key@offset``
    sources: List[str] = field(default_factory=list)  # every place it was found


def _sentence_at(text: str, offset: int) -> str:
    """The sentence around ``offset`` (bounded, one line)."""
    start = 0
    for m in _SENTENCE_END.finditer(text):
        if m.end() > offset:
            break
        start = m.end()
    end = len(text)
    for m in _SENTENCE_END.finditer(text, offset):
        end = m.start()
        break
    sentence = re.sub(r"\s+", " ", text[start:end]).strip()
    if len(sentence) > MAX_EVENT_CHARS:
        # keep the part around the date, not the beginning of a long paragraph
        cut = max(0, offset - start - MAX_EVENT_CHARS // 2)
        sentence = sentence[cut:cut + MAX_EVENT_CHARS].strip()
    return sentence


def build_timeline(doc: Document) -> List[TimelineEntry]:
    """The dated events of a document, oldest first ([] when it has none).

    Uses the elements already extracted (``doc.elements``) so the dates are
    the same ones the facts carry, and reads the sentence around each date
    from the section it was found in.
    """
    from .formats import extract_elements

    elements = doc.elements or extract_elements(doc)
    sections = {s.key or s.heading or "text": s for s in doc.norm_sections()}
    if (doc.summary or "").strip():
        sections.setdefault("summary", Section(heading="summary", text=doc.summary, key="summary"))
    entries: List[TimelineEntry] = []
    seen: dict = {}
    for element in elements:
        if element.category != "date" or not _ISO.match(element.normalized or ""):
            continue
        key, _, offset = (element.locator or "").partition("@")
        section = sections.get(key)
        if section is None:
            continue
        try:
            at = int(offset or 0)
        except ValueError:
            at = 0
        event = _sentence_at(section.text or "", at)
        if not event:
            continue
        dedupe = (element.normalized, event.casefold())
        if dedupe in seen:
            hit = seen[dedupe]
            if element.locator and element.locator not in hit.sources:
                hit.sources.append(element.locator)
            continue
        entry = TimelineEntry(date=element.normalized, event=event, locator=element.locator,
                              sources=[element.locator] if element.locator else [])
        seen[dedupe] = entry
        entries.append(entry)
        if len(entries) >= MAX_TIMELINE:
            break
    entries.sort(key=lambda e: (e.date, e.event.casefold()))
    return entries


def timeline_markdown(entries: List[TimelineEntry], limit: int = MAX_TIMELINE) -> str:
    """A ``## Timeline`` body: one dated line per event, with its source."""
    if not entries:
        return ""
    lines = []
    for entry in entries[:limit]:
        where = f" — `{entry.locator}`" if entry.locator else ""
        lines.append(f"- **{entry.date}** — {entry.event}{where}")
    if len(entries) > limit:
        lines.append(f"- … and {len(entries) - limit} more dated events")
    return "\n".join(lines)


def timeline_facts(entries: List[TimelineEntry], limit: int = MAX_TIMELINE) -> List[tuple]:
    """``(category, text)`` facts for the timeline (``date — event``, no repeat)."""
    out: List[tuple] = []
    for e in entries[:limit]:
        event = e.event
        # the sentence usually contains the date; do not say it twice
        event = re.sub(r"\b" + re.escape(e.date) + r"\b", "", event, count=1)
        event = re.sub(r"\s{2,}", " ", event).strip(" ,;:—-")
        out.append(("event", f"{e.date} — {event}" if event else e.date))
    return out


def timeline_observations(entries: List[TimelineEntry], limit: int = MAX_TIMELINE) -> List[tuple]:
    """``(category, text, locator)`` for the note writer: the event keeps its place."""
    out: List[tuple] = []
    for e in entries[:limit]:
        event = re.sub(r"\b" + re.escape(e.date) + r"\b", "", e.event, count=1)
        event = re.sub(r"\s{2,}", " ", event).strip(" ,;:—-")
        out.append(("event", f"{e.date} — {event}" if event else e.date, e.locator))
    return out


def earliest(entries: List[TimelineEntry]) -> Optional[str]:
    return entries[0].date if entries else None


def latest(entries: List[TimelineEntry]) -> Optional[str]:
    return entries[-1].date if entries else None
