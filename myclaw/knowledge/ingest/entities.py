"""Entities of a source: the people, products, organisations and places it names (2026-11-30).

A note that says "OpenAI released GPT-5" is more useful when "OpenAI" and
"GPT-5" are things the base knows about, with the notes that mention them.
This module turns the ``name`` elements of a source into entity notes and
links the source to them with ``mentions``.

Two rules keep it honest:

* an entity exists only when the source really names it (the name comes from
  the extracted elements, with the locator of the text);
* the same thing written two ways is one entity — ``OpenAI`` and ``Open AI``
  resolve to the same note through its aliases, so the graph does not fill
  with near-duplicates.

Nothing is invented: no model call, no guessing of relationships beyond
"this note mentions this name".
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .model import Document

MAX_ENTITIES = 60           # entity notes one source may create
MAX_ALIASES = 8             # other spellings kept on one entity
MIN_NAME_CHARS = 3
# A name that is only a common word or a unit is not an entity.
_NOT_ENTITY = frozenset({
    "the", "and", "for", "with", "from", "this", "that", "these", "those", "note", "notes",
    "source", "sources", "page", "pages", "file", "files", "table", "figure", "chapter",
    "section", "summary", "contents", "diagram", "links", "problems", "example", "examples",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "january", "february", "march", "april", "may", "june", "july", "august", "september",
    "october", "november", "december", "windows", "linux", "macos", "python", "javascript",
})


@dataclass
class Entity:
    """One thing a source names."""
    name: str
    kind: str = "thing"                 # person | organisation | product | place | thing
    aliases: List[str] = field(default_factory=list)
    locators: List[str] = field(default_factory=list)

    def key(self) -> str:
        return entity_key(self.name)


def entity_key(name: str) -> str:
    """The comparable form of a name (``Open AI`` and ``OpenAI`` are one thing)."""
    text = re.sub(r"[^\w\s-]", " ", (name or "").casefold())
    return re.sub(r"\s+", "", text)


def _kind_of(name: str) -> str:
    """A best-effort kind from the shape of the name (never a guess about facts)."""
    words = name.split()
    if len(words) >= 2 and all(w[:1].isupper() for w in words):
        return "person"          # "Adrian Popescu"
    if re.search(r"\b(Inc|Ltd|GmbH|Corp|LLC|Foundation|University|Institute)\b", name):
        return "organisation"
    if re.search(r"\d", name):
        return "product"         # "GPT-5", "iPhone 15"
    return "thing"


def extract_entities(doc: Document) -> List[Entity]:
    """The entities a document names, with the places it names them.

    Built from the ``name`` elements (so every entity is really in the text)
    and merged by :func:`entity_key`, so two spellings of one name become one
    entity with an alias. A name that is only the tail of a longer name the
    source already gave ("Popescu" after "Adrian Popescu") is not a second
    entity — it is the same person, and a note per fragment would be noise.
    """
    from .formats import extract_elements

    elements = doc.elements or extract_elements(doc)
    by_key: Dict[str, Entity] = {}
    for element in elements:
        if element.category != "name":
            continue
        name = re.sub(r"\s+", " ", element.value or "").strip()
        if len(name) < MIN_NAME_CHARS or name.split()[0].casefold() in _NOT_ENTITY:
            continue
        key = entity_key(name)
        if not key:
            continue
        hit = by_key.get(key)
        if hit is None:
            if len(by_key) >= MAX_ENTITIES:
                continue
            hit = Entity(name=name, kind=_kind_of(name))
            by_key[key] = hit
        elif name != hit.name and name not in hit.aliases and len(hit.aliases) < MAX_ALIASES:
            hit.aliases.append(name)
        if element.locator and element.locator not in hit.locators:
            hit.locators.append(element.locator)
    # drop a name that is only a fragment of a longer one (same words, in order)
    names = [e.name.casefold() for e in by_key.values()]
    out: List[Entity] = []
    for entity in by_key.values():
        low = entity.name.casefold()
        if any(low != other and low in other for other in names):
            continue
        out.append(entity)
    return out


def entity_permalink(entity: Entity) -> str:
    """A stable permalink for an entity note (the same name always the same note)."""
    from .notes import slug, short_hash

    readable = slug(entity.name, 50) or "entity"
    return f"entity-{readable}-{short_hash(entity_key(entity.name), 8)}"


def entity_note(entity: Entity, source: str) -> Tuple[str, str, List[str], List[Tuple[str, str]]]:
    """``(permalink, title, tags, facts)`` of an entity note.

    The note says what the source says about the name and where — it does not
    claim anything the source does not.
    """
    permalink = entity_permalink(entity)
    facts: List[Tuple[str, str]] = [("entity_kind", entity.kind)]
    if entity.aliases:
        facts.append(("also_known_as", ", ".join(entity.aliases)))
    for locator in entity.locators[:10]:
        facts.append(("mentioned_in", f"{source}#{locator}"))
    return permalink, entity.name, ["entity", entity.kind], facts


def entity_relations(entities: List[Entity]) -> List[Tuple[str, str]]:
    """``(relation, target permalink)`` links from a source note to its entities."""
    return [("mentions", entity_permalink(e)) for e in entities]


def merge_entities(groups: List[List[Entity]]) -> List[Entity]:
    """One entity per name across several sources (aliases and locators merged)."""
    by_key: Dict[str, Entity] = {}
    for group in groups:
        for entity in group:
            key = entity.key()
            hit = by_key.get(key)
            if hit is None:
                by_key[key] = Entity(name=entity.name, kind=entity.kind,
                                     aliases=list(entity.aliases), locators=list(entity.locators))
                continue
            for alias in entity.aliases:
                if alias not in hit.aliases and len(hit.aliases) < MAX_ALIASES:
                    hit.aliases.append(alias)
            for locator in entity.locators:
                if locator not in hit.locators:
                    hit.locators.append(locator)
    return list(by_key.values())


def find_existing(base: str, entity: Entity) -> Optional[str]:
    """The permalink of an entity note that already exists for this name (None)."""
    try:
        from myclaw.knowledge.storage import read_note

        permalink = entity_permalink(entity)
        if read_note(permalink, base) is not None:
            return permalink
        for alias in entity.aliases:
            other = Entity(name=alias)
            if read_note(entity_permalink(other), base) is not None:
                return entity_permalink(other)
    except Exception:  # a lookup problem must not stop the import
        return None
    return None
