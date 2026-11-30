"""
Tools — Knowledge Base
"""

import asyncio
import logging
from typing import Any, Dict, List, Optional

from .core import (
    WORKSPACE, TOOLBOX_DIR, TOOLBOX_REG, TOOLBOX_DOCS,
    ALLOWED_COMMANDS, BLOCKED_COMMANDS,
    _rate_limiter, _tool_audit_logger,
    _agent_registry, _job_queue, _user_chat_ids, _notification_callback,
    _runtime_config,
    TOOLS, TOOL_SCHEMAS,
    validate_path,
    get_parallel_executor,
    is_tool_independent,
)

from datetime import datetime, timezone
import re
from ..knowledge import (
    write_note, read_note, delete_note, list_notes, search_notes,
    get_related_entities, build_context, sync_knowledge, get_all_tags,
    Observation, Relation
)
# 2026-10-23 (KB phase 0): note text, backlinks and tag search for the tools.
from ..knowledge.graph import get_backlinks, note_snippet, note_text, shorten_text
from ..knowledge.storage import get_note_by_tag
from ..knowledge.validation import NoteValidationError, normalize_note_input

# 2026-10-23 (KB phase 0): how much text the tools show.
READ_TEXT_CHARS = 6000
SEARCH_SNIPPET_CHARS = 160

logger = logging.getLogger(__name__)

# ── Knowledge Tools ───────────────────────────────────────────────────────────

def write_to_knowledge(
    title: str,
    content: str,
    tags: str = "",
    observations: str = "",
    relations: str = "",
    user_id: str = "default",
    captured_at: str = "",
) -> str:
    """
    Write a note to the knowledge base (it appears in the Knowledge graph).

    title: short specific title (becomes the note's name; writing the same title again replaces the note)
    content: the text of the note (plain text or markdown)
    tags: 1-4 comma-separated topic words, e.g. "homelab, linux" — always add some
    observations: facts, one per line as "category | text", e.g. "spec | 32 GB RAM";
                  optionally "category | text | source: where it comes from", e.g.
                  "spec | 32 GB RAM | source: output of free -g" (a URL, "tool …" or
                  "chat …" works without "source:"); other "|" stay part of the text
    relations: links to other notes, one per line as "relation | Other note title",
               e.g. "runs_on | Home server" — link to notes that already exist (search_knowledge first)
    user_id: User ID for multi-user isolation
    captured_at: Optional ISO date/timestamp for when the facts were captured (defaults to current UTC time; pass "unknown" for undated historical notes)
    """
    try:
        # Parse tags
        tag_list = [t.strip() for t in tags.split(",") if t.strip()]
        obs_captured = str(captured_at or "").strip() or datetime.now(timezone.utc).isoformat(timespec="seconds")

        # Parse observations
        obs_list = []
        if observations:
            for line_number, raw_line in enumerate(observations.strip().split("\n"), 1):
                line = raw_line.strip()
                if not line:
                    continue
                if "|" not in line:
                    raise NoteValidationError(
                        f"observation line {line_number} is missing ' | '. "
                        "Use 'category | fact text' for every fact."
                    )
                category, obs_content = line.split("|", 1)
                # 2026-10-24 (KB phase 2): optional third field = source, only
                # when marked ("source: …", a URL, "tool …", "chat …") — a fact
                # may contain pipes ("ps aux | grep python").
                source = None
                if "|" in obs_content:
                    head, tail = obs_content.rsplit("|", 1)
                    mark = " ".join(tail.split())
                    if mark.lower().startswith("source:"):
                        source = mark[len("source:"):].strip() or None
                    elif mark.lower().startswith(("http://", "https://", "tool ", "chat ")):
                        source = mark
                    if source:
                        obs_content = head
                obs_list.append(Observation(
                    category=category.strip(),
                    content=obs_content.strip(),
                    tags=[],
                    provenance_path=source,
                    captured_at=obs_captured,
                ))

        # Parse relations
        rel_list = []
        if relations:
            for line_number, raw_line in enumerate(relations.strip().split("\n"), 1):
                line = raw_line.strip()
                if not line:
                    continue
                if "|" not in line:
                    raise NoteValidationError(
                        f"relation line {line_number} is missing ' | '. "
                        "Use 'relation | Other note title' for every relation."
                    )
                rel_type, target = line.split("|", 1)
                rel_list.append(Relation(
                    relation_type=rel_type.strip(),
                    target=target.strip()
                ))

        note = normalize_note_input(
            title=title,
            content=content,
            tags=tag_list,
            observations=obs_list,
            relations=rel_list,
            strict=True,
        )

        # Create note
        permalink = write_note(
            name=note.title,
            title=note.title,
            content=note.content,
            observations=note.observations,
            relations=note.relations,
            tags=note.tags,
            user_id=user_id,
            origin="agent",  # 2026-10-24 (KB phase 4 review): "I …" here is the agent
        )

        return f"✅ Knowledge note created: [{note.title}](memory://{permalink})"
    except NoteValidationError as e:
        logger.info("Rejected invalid knowledge input: %s", e)
        return f"Error writing knowledge: {e}"
    except Exception as e:
        logger.error(f"Failed to write knowledge: {e}")
        return f"Error writing knowledge: {e}"


def _extract_search_terms(query: str) -> List[str]:
    """Extract potential search terms from a query for suggestions.

    Args:
        query: The original search query

    Returns:
        List of extracted terms (words > 3 chars, bigrams)
    """
    cleaned = re.sub(r'[^\w\s]', ' ', query.lower())
    words = [w for w in cleaned.split() if len(w) > 3]

    terms = words[:5]  # Single words

    # Add bigrams
    if len(words) >= 2:
        bigrams = [f"{words[i]} {words[i+1]}" for i in range(min(len(words) - 1, 3))]
        terms.extend(bigrams)

    return list(dict.fromkeys(terms))  # Remove duplicates, preserve order


# 2026-10-23 (KB phase 0): ``tag:name`` terms in a search_knowledge query.
_TAG_RE = re.compile(r"(?<!\S)tag:([\w][\w\-/.]*)", re.IGNORECASE)
# Only AND / OR are dropped when they dangle; a NOT is never turned into a
# positive term (review 2026-10-23: "tag:homelab NOT nas" searched for "nas").
_DANGLING_OP_RE = re.compile(r"^(?:(?:AND|OR)\s+)+|(?:\s+(?:AND|OR|NOT))+$|^(?:AND|OR|NOT)$")
# "NOT term" / "NOT \"a phrase\"" (uppercase NOT only — "is not working" is text)
_NOT_TERM_RE = re.compile(r'(?<!\S)NOT\s+("[^"]*"|[^\s()"]+)')


def _split_tag_terms(query: str):
    """``(text query, [tags])`` — the ``tag:name`` terms taken out of the query.

    Without ``tag:`` terms the query comes back unchanged.
    """
    if not _TAG_RE.search(query or ""):
        return (query or "").strip(), []
    tags = [t.lower().rstrip(".") for t in _TAG_RE.findall(query or "")]
    rest = " ".join(_TAG_RE.sub(" ", query or "").split())
    rest = re.sub(r"\b(?:AND|OR)\s+(?=(?:AND|OR|NOT)\b)", "", rest)  # "a AND OR b", "AND NOT b"
    rest = _DANGLING_OP_RE.sub("", rest).strip()
    return rest, tags


def _split_negations(text: str):
    """``(positive query, [negated terms])`` when ``text`` starts with NOT.

    FTS5 cannot start a query with NOT, so "NOT nas" / "NOT nas backup" are
    run as "everything in scope (or: backup) except notes matching nas".
    Other queries come back unchanged with no negated terms.
    """
    if not text.startswith("NOT "):
        return text, []
    negated = [m.strip('"') for m in _NOT_TERM_RE.findall(text)]
    positive = " ".join(_NOT_TERM_RE.sub(" ", text).split())
    positive = re.sub(r"\b(?:AND|OR)\s+(?=(?:AND|OR)\b)", "", positive)
    positive = _DANGLING_OP_RE.sub("", positive).strip()
    return positive, [n for n in negated if n.strip(" *")]


def _matches_term(note: Any, term: str) -> bool:
    """Does the note's title or text contain ``term`` (a word, prefix* or phrase)?"""
    prefix = term.endswith("*")
    words = term.rstrip("*").split()
    if not words:
        return False
    pattern = r"\b" + r"\s+".join(re.escape(w) for w in words) + (r"\w*" if prefix else r"\b")
    hay = f"{getattr(note, 'title', '')}\n{getattr(note, 'content', '')}"
    return bool(re.search(pattern, hay if isinstance(hay, str) else "", re.IGNORECASE))


def _exclude(notes: list, negated: List[str], user_id: str) -> list:
    """``notes`` without those matching any negated term (index or text)."""
    if not negated:
        return notes
    hit: set = set()
    for term in negated:
        q = f'"{term}"' if " " in term else term
        try:
            hit.update(n.permalink for n in search_notes(q, user_id, 200, boolean=True))
        except Exception as e:
            logger.debug("NOT %s: index search failed: %s", term, e)
    return [n for n in notes
            if n.permalink not in hit and not any(_matches_term(n, t) for t in negated)]


def _note_tags(note: Any) -> set:
    """Frontmatter tags and the tags of the note's facts, lower case."""
    out = set()
    for t in (getattr(note, "tags", None) or []):
        if isinstance(t, str):
            out.add(t.lower().lstrip("#"))
    for obs in (getattr(note, "observations", None) or []):
        for t in (getattr(obs, "tags", None) or []):
            if isinstance(t, str):
                out.add(t.lower().lstrip("#"))
    return out


def _notes_with_tag(tag: str, user_id: str) -> list:
    """Notes having ``tag`` (frontmatter or fact tags)."""
    try:
        notes = list(get_note_by_tag(tag, user_id) or [])
    except Exception as e:
        logger.debug("get_note_by_tag(%s) failed: %s", tag, e)
        notes = []
    notes = [n for n in notes if tag in _note_tags(n)]
    if not notes:
        # older indexes only know fact tags; frontmatter tags are in the files
        notes = [n for n in list_notes(user_id) if tag in _note_tags(n)]
    return notes


def search_knowledge(query: str, limit: int = 5, user_id: str = "default",
                     mode: str = "auto") -> str:
    """
    Search the knowledge base using four concurrent strategies: words, meaning,
    graph relationships, and capture time.

    When no results are found, returns an actionable guidance payload that includes:
    - Confirmation that no results were found
    - Suggestion to try broader search terms
    - Explicit recommendation to call write_to_knowledge() to create a new entry
    - Pointer to list_knowledge() to inspect existing entries
    - Tips for improving search (different keywords, checking for typos)

    Args:
        query: Search query (supports AND, OR, NOT, "quoted phrases", prefix*,
               and tag:name to keep only notes with that tag; a query that
               starts with NOT means "every note (with the tags) except")
        limit: Maximum number of results (default: 5)
        user_id: User ID for multi-user isolation
        mode: Deprecated compatibility argument; all four strategies always run.

    Returns:
        Formatted search results, or standardized "no results" payload with guidance.
    """
    try:
        # 2026-10-23 (KB phase 0): AND/OR/NOT really work (boolean=True), and
        # tag:name filters by tag; a query of only tags lists the tagged notes.
        text_query, tags = _split_tag_terms(query)
        # Review fix: a leading NOT means "everything in scope except" — the
        # NOT terms filter the result, they are never searched for.
        positive, negated = _split_negations(text_query)
        try:
            limit = max(1, int(limit))
        except (TypeError, ValueError):
            limit = 5
        fetch = limit * 4 if (tags or negated) else limit
        search_query = positive or " ".join(tags or negated) or query
        search_info: Dict[str, Any] = {}
        notes = []
        if search_query:
            from ..knowledge.recall import parallel_recall

            notes = parallel_recall(
                search_query, user_id, fetch, info=search_info, boolean=True)
        if not positive and tags:
            # Tag-only queries are filter/browse operations; still execute all
            # four searches, then include every exact tag match.
            notes = list({n.permalink: n for n in notes + _notes_with_tag(tags[0], user_id)}.values())
        elif not positive and negated:
            # "NOT term" means browse all notes except those containing term.
            notes = list_notes(user_id)
        if tags:
            notes = [n for n in notes if all(t in _note_tags(n) for t in tags)]
        notes = _exclude(list(notes or []), negated, user_id)
        notes = notes[:limit]
        mode_note = ""
        if str(mode) not in {"auto", "fts", "semantic", "hybrid"}:
            mode_note = f"(Unknown legacy search mode '{mode}'; all four searches were used.)"
        partial_note = ""
        if search_info.get("partial"):
            statuses = search_info.get("strategies", {})
            failed = [
                f"{name}: {detail.get('fallback') or statuses.get(name, 'unavailable')}"
                for name, detail in search_info.get("strategy_details", {}).items()
                if detail.get("fallback")
            ]
            missing = [
                f"{name}: {status}"
                for name, status in statuses.items()
                if status != "ok" and not any(item.startswith(f"{name}:") for item in failed)
            ]
            partial_note = (
                "Search is partial; not all four strategies returned results ("
                + "; ".join(failed + missing)
                + "). Do not treat this as proof the knowledge base has no answer."
            )

        if not notes:
            # Generate actionable guidance for empty results
            suggested_terms = _extract_search_terms(positive if (tags or negated) else query)

            # Build broader query suggestion
            broader_query = " OR ".join(suggested_terms[:3]) if len(suggested_terms) > 1 else query

            lines = [
                f"🔍 No results found for: '{query}'",
                "",
                "💡 Suggestions:",
            ]
            if mode_note:
                lines.insert(1, mode_note)
            if partial_note:
                lines.insert(1, partial_note)
            else:
                lines.insert(1, "All four search strategies completed.")

            if suggested_terms:
                lines.append(f"  • Try broader search terms: '{broader_query}'")
            if tags:
                lines.append("  • Check the tag name: list_knowledge_tags() lists every tag")

            lines.extend([
                "  • Check for typos in your query",
                "  • Use different keywords or synonyms",
                "",
                "📝 Actions you can take:",
                "  • Create a new knowledge entry: write_to_knowledge(title='Your Topic', content='Details...')",
                "  • Browse existing entries: list_knowledge()",
                "  • Search with different terms: search_knowledge(query='alternate keywords')",
                "",
                "📚 The knowledge base grows as you add information. Consider saving useful findings!"
            ])

            return "\n".join(lines)

        lines = [f"🔍 Search results for '{query}':", ""]
        if mode_note:
            lines[1:1] = [mode_note]
        lines[1:1] = ["All four searches were attempted: words, meaning, graph, and time."]
        if partial_note:
            lines[1:1] = [partial_note]

        for i, note in enumerate(notes, 1):
            lines.append(f"{i}. **{note.title}** ([{note.permalink}](memory://{note.permalink}))")
            matched = search_info.get("strategies_by_note", {}).get(note.permalink, [])
            if matched:
                lines.append(f"   Found by: {', '.join(matched)}")
            snippet = note_snippet(note, SEARCH_SNIPPET_CHARS)
            if snippet:
                lines.append(f"   {snippet}")
            if note.observations:
                for obs in note.observations[:2]:  # Show first 2 observations
                    lines.append(f"   - [{obs.category}] {shorten_text(obs.content, 80)}")
            if note.tags:
                lines.append(f"   Tags: {', '.join(f'#{tag}' for tag in note.tags)}")
            lines.append("")
        lines.append("Read a whole note with read_knowledge(permalink).")

        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Failed to search knowledge: {e}")
        return f"Error searching knowledge: {e}"


def _unresolved_links(permalink: str, user_id: str) -> list:
    """(relation, target) of links whose target note does not exist yet."""
    from ..knowledge.db import KnowledgeDB

    try:
        with KnowledgeDB(user_id) as db:
            if not hasattr(db, "get_unresolved_relations"):
                return []
            entity = db.get_entity_by_permalink(permalink)
            if not entity:
                return []
            return list(db.get_unresolved_relations(entity.id) or [])
    except Exception as e:
        logger.debug("Unresolved links of %s unavailable: %s", permalink, e)
        return []


def read_knowledge(permalink: str, user_id: str = "default", offset: int = 0) -> str:
    """
    Read a specific knowledge note by permalink: its text, facts, links,
    tags and the notes that link to it.

    A long note is returned in pages of about 6 000 characters; the answer
    says which part it is and the offset to ask for the next one.

    permalink: The note's permalink/identifier
    user_id: User ID for multi-user isolation
    offset: character to start at (0 = the beginning; the answer gives the next one)
    """
    try:
        note = read_note(permalink, user_id)

        if not note:
            return (f"Note not found: {permalink}. Use search_knowledge(query) or "
                    "list_knowledge() to find the right permalink.")

        from ..knowledge.db import touch_access

        touch_access(user_id, [note.permalink])

        lines = [
            f"# {note.title}",
            f"Permalink: {note.permalink}",
            ""
        ]

        # 2026-10-23 (KB phase 0): the note's text (agents only saw facts).
        aliases = [a for a in (getattr(note, "aliases", None) or []) if isinstance(a, str) and a]
        if aliases:
            lines.append(f"Aliases: {', '.join(aliases)}")
        metadata = getattr(note, "metadata", None)
        if isinstance(metadata, dict) and metadata:
            meta = ", ".join(f"{k}: {v}" for k, v in metadata.items()
                             if k not in ("aliases", "tags", "title", "permalink"))
            if meta:
                lines.append(f"Metadata: {shorten_text(meta, 400)}")
        if aliases or (isinstance(metadata, dict) and metadata):
            lines.append("")

        text = note_text(note)
        if text:
            # 2026-11-30: a long note is read in pages instead of being cut at
            # 6 000 characters — the rest of the note is not lost, the agent
            # asks for the next page (``offset``).
            total = len(text)
            start = max(0, int(offset or 0))
            if start >= total and total:
                lines.append(f"(offset {start} is past the end of the note, which has {total} "
                             "characters; read it from offset 0)")
                start = 0
            page = text[start:start + READ_TEXT_CHARS]
            if start or len(page) < total:
                end = start + len(page)
                lines.append(f"(text {start + 1}–{end} of {total} characters"
                             + (f"; read the next page with offset={end}" if end < total else "")
                             + ")")
            lines.append(page)
            lines.append("")

        if note.observations:
            lines.append("## Observations")
            for obs in note.observations:
                # 2026-10-24 (KB phase 2): where the fact comes from
                src = getattr(obs, "provenance_path", None)
                lines.append(f"- [{obs.category}] {obs.content}" + (f" (source: {src})" if src else ""))
            lines.append("")

        if note.relations:
            lines.append("## Relations")
            for rel in note.relations:
                lines.append(f"- {rel.relation_type} → [[{rel.target}]]")
            lines.append("")

        unresolved = _unresolved_links(note.permalink, user_id)
        if unresolved:
            lines.append("Links to notes that do not exist yet: "
                         + ", ".join(f"{r} → [[{t}]]" for r, t in unresolved))
            lines.append("")

        try:
            backlinks = get_backlinks(note.permalink, user_id)
        except Exception as e:
            logger.debug("Backlinks of %s unavailable: %s", note.permalink, e)
            backlinks = []
        if backlinks:
            lines.append("Linked from:")
            for b in backlinks:
                lines.append(f"- {b['name']} ({b['permalink']}) — {b['relation_type']}")
            lines.append("")

        if note.tags:
            lines.append(f"Tags: {', '.join(f'#{tag}' for tag in note.tags)}")

        return "\n".join(lines).rstrip() + "\n"
    except Exception as e:
        logger.error(f"Failed to read knowledge: {e}")
        return f"Error reading knowledge: {e}"


def get_knowledge_context(permalink: str, depth: int = 2, user_id: str = "default") -> str:
    """
    Build context for a knowledge entity including related entities.

    permalink: The starting entity's permalink
    depth: How many relationship hops to include (default: 2)
    user_id: User ID for multi-user isolation
    """
    try:
        context = build_context(permalink, user_id, depth)
        return context
    except Exception as e:
        logger.error(f"Failed to build context: {e}")
        return f"Error building context: {e}"


def list_knowledge(user_id: str = "default", limit: int = 20) -> str:
    """
    List recent knowledge notes.

    user_id: User ID for multi-user isolation
    limit: Maximum number of notes to list
    """
    try:
        notes = list_notes(user_id)
        notes = notes[:limit]

        if not notes:
            return "Knowledge base is empty."

        lines = [f"📚 Knowledge Notes ({len(notes)} shown):", ""]

        for note in notes:
            lines.append(f"- **{note.title}** ([{note.permalink}](memory://{note.permalink}))")
            if note.tags:
                lines.append(f"  Tags: {', '.join(f'#{tag}' for tag in note.tags)}")

        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Failed to list knowledge: {e}")
        return f"Error listing knowledge: {e}"


def sync_knowledge_base(user_id: str = "default") -> str:
    """
    Synchronize the knowledge base (re-index all files).

    user_id: User ID for multi-user isolation
    """
    try:
        result = sync_knowledge(user_id)
        total = result['added'] + result['updated'] + result['deleted']
        return (
            f"✅ Sync complete: {total} changes\n"
            f"  Added: {result['added']}\n"
            f"  Updated: {result['updated']}\n"
            f"  Deleted: {result['deleted']}"
        )
    except Exception as e:
        logger.error(f"Failed to sync knowledge: {e}")
        return f"Error syncing knowledge: {e}"


def get_related_knowledge(permalink: str, user_id: str = "default", depth: int = 1) -> str:
    """
    Get entities related to a knowledge note.

    permalink: The note's permalink
    depth: Relationship depth to traverse (default: 1)
    user_id: User ID for multi-user isolation
    """
    try:
        related = get_related_entities(permalink, user_id, depth)

        if not related:
            return f"No related entities found for: {permalink}"

        lines = [f"🔗 Related to [{permalink}]:", ""]

        for r in related:
            lines.append(f"- {r['relation_type']} → **{r['name']}** (depth: {r['depth']})")

        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Failed to get related knowledge: {e}")
        return f"Error getting related knowledge: {e}"


def list_knowledge_tags(user_id: str = "default") -> str:
    """
    List all tags used in the knowledge base.

    user_id: User ID for multi-user isolation
    """
    try:
        tags = get_all_tags(user_id)

        if not tags:
            return "No tags found in knowledge base."

        return "🏷️ Tags:\n" + " ".join(f"#{tag}" for tag in tags)
    except Exception as e:
        logger.error(f"Failed to list tags: {e}")
        return f"Error listing tags: {e}"



# ── KB phase 2 (2026-10-24): quality tools ───────────────────────────────────
# Read-mostly: listing conflicts / categories / duplicates, and resolving ONE
# conflict. Merging notes or categories rewrites many files, so it is a user
# action in the Web UI (Knowledge page), not an agent tool.

def knowledge_conflicts(permalink: str = "", user_id: str = "default") -> str:
    """
    List open conflicts: facts of the same category on the same note that
    contradict each other (e.g. "32 GB RAM" and "64 GB RAM").

    permalink: only this note (empty = every note)
    user_id: User ID for multi-user isolation
    """
    from ..knowledge.quality import list_conflicts

    try:
        items = list_conflicts(user_id, permalink=(permalink or "").strip())
    except Exception as e:
        logger.warning("knowledge_conflicts failed: %s", e)
        return f"Could not list conflicts: {e}. Try sync_knowledge_base() and ask again."
    where = f" in {permalink}" if permalink else ""
    if not items:
        return f"No open conflicts{where}. Facts that contradict each other are flagged when a note is saved."
    lines = [f"⚠ {len(items)} open conflict(s){where}:", ""]
    for c in items:
        lines.append(f"#{c['id']} {c['title'] or c['permalink']} ({c['permalink']}) [{c['category']}]")
        lines.append(f"   a: {c['a']}")
        lines.append(f"   b: {c['b']}")
    lines += ["", "Check which one is true (ask the user if unsure), then call "
              "resolve_knowledge_conflict(conflict_id, keep) with keep = \"a\", \"b\" or \"both\"."]
    return "\n".join(lines)


def resolve_knowledge_conflict(conflict_id: int, keep: str, user_id: str = "default") -> str:
    """
    Resolve one conflict from knowledge_conflicts().

    conflict_id: the number shown as #id
    keep: "a" or "b" removes the other fact from the note (the old version is kept
          in .trash); "both" means both facts are right — the pair is not flagged again
    user_id: User ID for multi-user isolation
    """
    from ..knowledge.quality import resolve_conflict

    try:
        result = resolve_conflict(user_id, conflict_id, keep)
    except ValueError as e:
        return f"Cannot resolve: {e} Example: resolve_knowledge_conflict(12, \"a\")."
    except LookupError as e:
        return f"{e} Call knowledge_conflicts() to see the open conflicts and their ids."
    except Exception as e:
        logger.warning("resolve_knowledge_conflict failed: %s", e)
        return f"Could not resolve conflict {conflict_id}: {e}"
    return ("✅ " if result.get("changed") else "") + result.get("message", "Done.")


def knowledge_categories(user_id: str = "default") -> str:
    """
    List the fact categories (the [category] of "- [category] text" lines) with
    how many facts use each, and suggestions of categories that should be merged.

    user_id: User ID for multi-user isolation
    """
    from ..knowledge.quality import list_categories

    try:
        data = list_categories(user_id)
    except Exception as e:
        logger.warning("knowledge_categories failed: %s", e)
        return f"Could not read the categories: {e}. Try sync_knowledge_base() and ask again."
    cats = data.get("categories") or []
    if not cats:
        return "No facts yet, so no categories. Facts are lines like \"- [setting] port 8080\"."
    lines = ["Fact categories (facts per category):"]
    for c in cats:
        variants = [v for v in (c.get("variants") or {}) if v != c["name"]]
        extra = f" (written as: {', '.join(variants)})" if variants else ""
        lines.append(f"- {c['name']}: {c['count']}{extra}")
    sugg = data.get("suggestions") or []
    if sugg:
        lines += ["", "Merge suggestions (the user can apply them on the Knowledge page → Tags & types):"]
        for s in sugg:
            lines.append(f"- \"{s['from']}\" ({s['from_count']}) → \"{s['to']}\" ({s['to_count']}): {s['reason']}")
    lines += ["", "When writing facts, reuse one of these categories."]
    return "\n".join(lines)


def find_duplicate_notes(user_id: str = "default") -> str:
    """
    List notes that look like duplicates of each other (same title, title is the
    other's alias, identical or nearly identical text). Preview only — nothing is changed.

    user_id: User ID for multi-user isolation
    """
    import concurrent.futures

    from ..knowledge.quality import find_duplicates

    # 2026-10-24 (KB phase 2 review): never hold up the agent's turn for long —
    # an 8 s budget inside, and at most ~10 s of waiting here.
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="kb-dups")
    try:
        future = pool.submit(find_duplicates, user_id, None, 30, True, 8.0)
        result = future.result(timeout=10)
    except concurrent.futures.TimeoutError:
        return ("Looking for duplicates takes too long for this knowledge base right now. "
                "Ask the user to use the Knowledge page (⧉ Find duplicates).")
    except Exception as e:
        logger.warning("find_duplicate_notes failed: %s", e)
        return f"Could not look for duplicates: {e}. Try sync_knowledge_base() and ask again."
    finally:
        pool.shutdown(wait=False)
    pairs = result.get("pairs") or []
    note = f"\n({result['message']})" if result.get("message") else ""
    if not pairs:
        return "No duplicate notes found." + note
    lines = [f"{len(pairs)} possible duplicate pair(s):{note}", ""]
    for d in pairs:
        k, x = d["keep"], d["drop"]
        lines.append(f"- keep {k['title']} ({k['permalink']}), merge {x['title']} ({x['permalink']}) "
                     f"into it — {', '.join(d['reasons'])}")
    lines += ["", "Merging is done by the user on the Knowledge page (Find duplicates → preview → merge); "
              "tell the user which pairs look right."]
    return "\n".join(lines)


# ── KB phase 4 (2026-10-24): distilled facts, scenarios, persona ─────────────
# Derived data (rebuilt from the notes); reading never changes a note.

def _distill_off_hint() -> str:
    from ..knowledge import distill as _d

    return ("" if _d.enabled() else
            "\n(Automatic distillation is off — Settings → Features → \"Distil facts, scenarios "
            "and a persona\" (knowledge.distill); distill_knowledge() runs it once.)")


def _fmt_fact(f: Dict[str, Any]) -> str:
    n = f["support"]
    flags = (" ⚠ conflicting" if f.get("conflicted") else "") + (" · about you" if f.get("about_user") else "")
    return (f"f{f['id']} [{f['category']}] {shorten_text(f.get('display') or f['text'], 200)} — confidence "
            f"{f['confidence']:.2f}, {n} note{'s' if n != 1 else ''}{flags}")


def list_facts(query: str = "", limit: int = 20, user_id: str = "default") -> str:
    """
    List distilled facts (L1): atomic facts deduplicated across notes, with a
    confidence and how many notes support them. Best first, or matching query.

    query: words to look for (empty = the most confident facts)
    limit: how many (1-100)
    user_id: User ID for multi-user isolation
    """
    from ..knowledge import distill as _d

    try:
        n = max(1, min(100, int(limit or 20)))
    except (TypeError, ValueError):
        return f"limit must be a number from 1 to 100 (got {limit!r}). Example: list_facts(\"ollama\", 10)."
    try:
        data = _d.list_facts(user_id, query=str(query or ""), limit=n)
    except Exception as e:
        logger.warning("list_facts failed: %s", e)
        return f"Could not list facts: {e}. Try distill_knowledge() and ask again."
    if not data.get("distilled"):
        return "Nothing is distilled yet. Call distill_knowledge() first." + _distill_off_hint()
    facts = data.get("facts") or []
    if not facts:
        return ((f"No distilled fact matches '{query}'. Try other words or search_knowledge()."
                 if query else "No distilled facts yet — notes need facts (- [category] text) or "
                 "first-person sentences (\"I prefer …\").") + _distill_off_hint())
    head = (f"{len(facts)} fact(s) matching '{query}':" if query
            else f"Top {len(facts)} of {data.get('total', len(facts))} fact(s):")
    lines = [head] + [f"- {_fmt_fact(f)}" for f in facts]
    lines.append("drill_down(\"f<id>\") shows the notes and lines behind a fact.")
    return "\n".join(lines)


def list_scenarios(query: str = "", user_id: str = "default") -> str:
    """
    List distilled scenarios (L2): groups of related facts (a note and the notes
    it links to, a tag, a name, a category) with a title and a short summary.

    query: words to look for (empty = the biggest scenarios)
    user_id: User ID for multi-user isolation
    """
    from ..knowledge import distill as _d

    try:
        data = _d.list_scenarios(user_id, query=str(query or ""), limit=20)
    except Exception as e:
        logger.warning("list_scenarios failed: %s", e)
        return f"Could not list scenarios: {e}. Try distill_knowledge() and ask again."
    if not data.get("distilled"):
        return "Nothing is distilled yet. Call distill_knowledge() first." + _distill_off_hint()
    items = data.get("scenarios") or []
    if not items:
        return ((f"No scenario matches '{query}'." if query else
                 "No scenarios yet — they form when at least two facts are related.")
                + _distill_off_hint())
    lines = [f"{len(items)} scenario(s){f' matching {query!r}' if query else ''}:"]
    for sc in items:
        lines.append(f"- s{sc['id']} {sc['title']} ({sc['size']} facts, {sc['notes']} notes, "
                     f"by {sc['grouped_by']}, confidence {sc['confidence']:.2f}): "
                     f"{shorten_text(sc['summary'], 240)}")
    lines.append("drill_down(\"s<id>\") lists its facts and their notes.")
    return "\n".join(lines)


def get_persona(user_id: str = "default") -> str:
    """
    The distilled persona (L3): a short summary of the user (preferences, setup,
    projects, people, habits, decisions) built from the notes, with confidence.
    It never contains secrets and does not replace the user profile (get_user_profile).

    user_id: User ID for multi-user isolation
    """
    from ..knowledge import distill as _d

    try:
        p = _d.get_persona(user_id)
    except Exception as e:
        logger.warning("get_persona failed: %s", e)
        return f"Could not read the persona: {e}. Try distill_knowledge() and ask again."
    if not p or not p.get("summary"):
        return ("No persona yet. It is built by distill_knowledge() from facts about the user "
                "(categories preference, person, decision, setting, habit, project, or sentences "
                "like \"I prefer …\")." + _distill_off_hint())
    lines = [f"Persona v{p['version']} ({p['created_at']}, confidence {p['confidence']:.2f}):",
             p["summary"], ""]
    for sec, items in (p.get("sections") or {}).items():
        lines.append(f"{(p.get('titles') or {}).get(sec, sec)}:")
        for it in items:
            lines.append(f"  - f{it['id']} {shorten_text(it['text'], 160)} ({it['confidence']:.2f})")
    lines.append("drill_down(\"persona\") shows the notes behind it.")
    return "\n".join(lines)


def drill_down(id: str, user_id: str = "default") -> str:
    """
    Show the notes and exact fact lines behind a distilled fact, scenario or the persona.

    id: "f12" (fact), "s3" (scenario) or "persona" — as shown by list_facts,
        list_scenarios, get_persona or the automatic context
    user_id: User ID for multi-user isolation
    """
    from ..knowledge import distill as _d

    try:
        data = _d.drill_down(id, user_id)
    except ValueError as e:
        return f"{e}. Use an id like \"f12\", \"s3\" or \"persona\" (from list_facts / list_scenarios)."
    except LookupError as e:
        return str(e)
    except Exception as e:
        logger.warning("drill_down failed: %s", e)
        return f"Could not trace {id}: {e}. Try distill_knowledge() and ask again."
    item = data["item"]
    if data["kind"] == "fact":
        lines = [f"Fact {_fmt_fact(item)}"]
        if item.get("merged_into"):
            lines.append(f"(merged into {item['merged_into']} — a near-duplicate by meaning)")
    elif data["kind"] == "scenario":
        lines = [f"Scenario s{item['id']} {item['title']}: {item['summary']}"]
    else:
        lines = [f"Persona v{item['version']}: {shorten_text(item['summary'], 400)}"]
    lines.append("")
    for f in data["facts"][:30]:
        if data["kind"] != "fact":
            lines.append(_fmt_fact(f))
        for e in f.get("evidence", [])[:10]:
            src = f" (source: {e['source']})" if e.get("source") else ""
            lines.append(f"   ↳ {e['title']} (memory://{e['permalink']}): {shorten_text(e['line'], 200)}{src}")
    lines += ["", f"Notes: {', '.join(data['notes']) or '—'} — read_knowledge(permalink) shows a whole note."]
    return "\n".join(lines)


def distill_knowledge(full: bool = False, user_id: str = "default") -> str:
    """
    Distil the knowledge base now: facts (deduplicated, with confidence),
    scenarios (related facts) and the persona. Only changed notes are read again.

    full: read every note again (a rebuild; normally not needed)
    user_id: User ID for multi-user isolation
    """
    from ..knowledge import distill as _d

    try:
        sync_knowledge(user_id)   # notes edited by hand are seen too
    except Exception as e:
        logger.info("distill_knowledge: sync skipped: %s", e)
    try:
        r = _d.distill(user_id, full=bool(full), budget_seconds=60.0, wait_lock=10.0)
    except Exception as e:
        logger.warning("distill_knowledge failed: %s", e)
        return f"Distillation failed: {e}. Try sync_knowledge_base() and then distill_knowledge() again."
    if not r.get("ok"):
        return r.get("message") or "Distillation did not run — try again in a minute."
    return ("✅ " + r["message"] + " Use list_facts(), list_scenarios(), get_persona()."
            + _distill_off_hint())


# ── v0.7.5: every knowledge tool uses the knowledge base of the current turn ──
# The tools defaulted to user "default" while the automatic search and saving
# in the Web UI used "webui", so agents could not find their own notes. A
# user_id the model passes no longer picks another (empty) knowledge base.
def _scoped(fn):
    import functools
    import inspect

    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        import time

        from ..knowledge import usage
        from myclaw.knowledge.scope import for_tool

        bound = sig.bind_partial(*args, **kwargs)
        bound.arguments["user_id"] = for_tool(bound.arguments.get("user_id"))
        if not usage.enabled():
            return fn(*bound.args, **bound.kwargs)
        # 2026-10-27: usage log — which agent used which notes, and why (never raises)
        t0 = time.perf_counter()
        out = fn(*bound.args, **bound.kwargs)
        usage.record_tool(fn.__name__, dict(bound.arguments), out,
                          (time.perf_counter() - t0) * 1000.0, str(bound.arguments["user_id"]))
        return out

    return wrapper


write_to_knowledge = _scoped(write_to_knowledge)
search_knowledge = _scoped(search_knowledge)
read_knowledge = _scoped(read_knowledge)
get_knowledge_context = _scoped(get_knowledge_context)
list_knowledge = _scoped(list_knowledge)
sync_knowledge_base = _scoped(sync_knowledge_base)
get_related_knowledge = _scoped(get_related_knowledge)
list_knowledge_tags = _scoped(list_knowledge_tags)
# KB phase 2 (2026-10-24)
knowledge_conflicts = _scoped(knowledge_conflicts)
resolve_knowledge_conflict = _scoped(resolve_knowledge_conflict)
knowledge_categories = _scoped(knowledge_categories)
find_duplicate_notes = _scoped(find_duplicate_notes)
# KB phase 4 (2026-10-24)
list_facts = _scoped(list_facts)
list_scenarios = _scoped(list_scenarios)
get_persona = _scoped(get_persona)
drill_down = _scoped(drill_down)
distill_knowledge = _scoped(distill_knowledge)
