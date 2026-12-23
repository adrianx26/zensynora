"""Knowledge base explorer for the Web UI: graph, notes, tags, search, editing.

Routes
------
GET    /api/knowledge/bases                 knowledge bases on this computer (folders) + counts
GET    /api/knowledge/graph?base=&limit=&cursor= note/edge pages plus stats and facets;
                                            omit limit for the legacy complete response
GET    /api/knowledge/note/{permalink}      one note: markdown, observations, links out, backlinks
POST   /api/knowledge/note                  create a note ({name, title?, tags?, content?})
PUT    /api/knowledge/note/{permalink}      replace a note's markdown ({content})
DELETE /api/knowledge/note/{permalink}      move a note to the base's .trash folder (undo: move it back)
GET    /api/knowledge/search?q=&base=&mode= four-way search; mode retained for compatibility
POST   /api/knowledge/sync?base=            re-index the markdown files into the database
POST   /api/knowledge/enrich?base=          add tags, facts and links to plain notes (default model)

Quality layer (KB phase 2, 2026-10-24):
GET    /api/knowledge/conflicts?base=&permalink=   open conflicts (contradicting facts)
POST   /api/knowledge/conflicts/{id}?base=         resolve one ({keep: "a" | "b" | "both"})
GET    /api/knowledge/categories?base=             fact categories with counts + merge suggestions
POST   /api/knowledge/categories/merge?base=       rename a category in every note ({from, to, dry_run})
GET    /api/knowledge/duplicates?base=             candidate pairs of duplicate notes (no changes)
POST   /api/knowledge/merge?base=                  merge two notes ({keep, drop, dry_run})
GET    /api/knowledge/merge-operations?base=       list durable merge journal entries
POST   /api/knowledge/merge-operations/{id}/rollback restore exact source snapshots
POST   /api/knowledge/merge-operations/{id}/recover  restore interrupted merge snapshots safely

Every change to note files has a preview (``dry_run``, default true) and keeps
the previous versions in the base's .trash folder. Applied merges also retain
exact, checksummed snapshots in .merge-journal for rollback. The note route returns
``conflicts`` and each fact's ``source``; graph nodes carry ``conflicts`` and
``categories``.

The markdown files are the source of truth, so the graph is read from them;
a relation to a note that does not exist (yet) is returned as a "missing"
node. The notes are private, so every route uses the settings guard (this
computer, or the admin API key).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shutil
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from fastapi import Path as PathParam, Query
from pydantic import BaseModel, Field

from myclaw.web.settings_api import guard

logger = logging.getLogger(__name__)
router = APIRouter()

BASE_RE = re.compile(r"^[\w.@-]{1,64}$")


def _root() -> Path:
    # 2026-10-23 (KB phase 0): honour knowledge.knowledge_dir (set_knowledge_root).
    from myclaw.knowledge.storage import knowledge_root

    return knowledge_root()


def _base(base: str | None) -> str:
    base = (base or "default").strip() or "default"
    if not BASE_RE.match(base) or base.startswith("."):
        raise HTTPException(status_code=400, detail="Unknown knowledge base.")
    return base


def _dir(base: str) -> Path:
    from myclaw.knowledge.storage import get_knowledge_dir

    return get_knowledge_dir(base)


def _iter_md(d: Path) -> list[Path]:
    """Every note file of a base, sub-folders included (2026-10-24, KB phase 5:
    imported Obsidian folders live in ``imported/<name>/``). Like the sync:
    dot-folders (``.trash``, ``.git``, ``.obsidian``) and symlinked folders are skipped."""
    import os

    out: list[Path] = []
    if not d.is_dir():
        return out
    for root, dirs, files in os.walk(d, followlinks=False):
        dirs[:] = sorted(x for x in dirs if not x.startswith(".") and not os.path.islink(os.path.join(root, x)))
        for name in files:
            if name.endswith(".md") and not name.startswith("."):
                p = Path(root) / name
                if p.is_file():
                    out.append(p)
    return out


def _note_files(base: str) -> list[Path]:
    return sorted(_iter_md(_dir(base)))


def _parse_all(base: str) -> list[Any]:
    from myclaw.knowledge.parser import parse_note

    notes = []
    for f in _note_files(base):   # 2026-11-06: every note (it was the first 2000)
        try:
            notes.append(parse_note(f))
        except Exception as e:  # a broken file must not hide the others
            logger.warning("Knowledge: cannot read %s: %s", f.name, e)
    return notes


def _slug(text: str) -> str:
    from myclaw.knowledge.storage import validate_permalink

    try:
        return validate_permalink(text)
    except ValueError:
        return ""


def _aliases(n: Any) -> list[str]:
    return [str(a).strip() for a in (getattr(n, "aliases", None) or []) if str(a).strip()]


class _Resolver:
    """Find the note a relation target ([[...]]) points to.

    2026-10-23 (KB phase 0): same order as ``KnowledgeDB.resolve_target`` —
    permalink, slug, name, title, alias (case-insensitive, no fuzzy matching) —
    so a link resolves in the graph exactly as in the database. Within one
    step the first note (by file name) wins.
    """

    def __init__(self, notes: list[Any]):
        # One lookup table per step, checked in order.
        self.tiers: list[dict[str, str]] = [{} for _ in range(6)]
        perm, slug, name, title, alias, extra = self.tiers
        for n in notes:
            pl = n.permalink
            self._add(perm, (pl or "").strip().lower(), pl)
            self._add(perm, (n.file_path.stem.lower() if n.file_path else ""), pl)
            self._add(slug, _slug(pl or ""), pl)
            self._add(name, (n.name or "").strip().lower(), pl)
            self._add(title, (n.title or "").strip().lower(), pl)
            for a in _aliases(n):
                self._add(alias, a.lower(), pl)
            # Before 0.7.5 phase 0 a target was also matched by the slug of a
            # name/title; kept as the last step so existing links still resolve.
            for k in (_slug(n.name or ""), _slug(n.title or ""), *(_slug(a) for a in _aliases(n))):
                self._add(extra, k, pl)

    @staticmethod
    def _add(table: dict[str, str], key: str, permalink: str) -> None:
        if key and key not in table:
            table[key] = permalink

    def __call__(self, target: str) -> tuple[str, bool]:
        # 2026-10-24: `[[Note|label]]`, `[[note.md]]` and `[[Note#Section]]` as in
        # KnowledgeDB.resolve_target (the '#' only in heading form, no spaces).
        t = (target or "").split("|", 1)[0].strip()
        if t.lower().endswith(".md"):
            t = t[:-3].strip()
        hit = self._lookup(t)
        if hit is None and "#" in t:
            head, _, section = t.partition("#")
            if head and section and not head.endswith(" ") and not section.startswith(" "):
                hit = self._lookup(head.strip())
        if hit is not None:
            return hit, True
        low, sl = t.lower(), _slug(t)
        return "missing:" + (sl or low), False

    def _lookup(self, t: str) -> str | None:
        low, sl = t.lower(), _slug(t)
        perm, slug, name, title, alias, extra = self.tiers
        for table, key in ((perm, low), (slug, sl), (name, low), (title, low), (alias, low),
                           (extra, sl)):
            if key and key in table:
                return table[key]
        return None


def _iso(dt: Any) -> str | None:
    try:
        return dt.isoformat() if dt else None
    except Exception:
        return None


def _note_tags(n: Any) -> list[str]:
    return [str(t) for t in (n.tags or []) if str(t).strip()]


def _body(content: str) -> str:
    """The note text without frontmatter, observations and relations (for previews)."""
    from myclaw.knowledge.parser import FRONTMATTER_PATTERN, OBSERVATION_PATTERN, RELATION_PATTERN

    text = FRONTMATTER_PATTERN.sub("", content or "", count=1)
    text = OBSERVATION_PATTERN.sub("", text)
    text = RELATION_PATTERN.sub("", text)
    text = re.sub(r"^#+ .*$", "", text, flags=re.MULTILINE)
    return re.sub(r"\n{2,}", "\n", text).strip()


def build_graph(base: str) -> dict[str, Any]:
    from myclaw.knowledge.quality import normalize_category

    notes = _parse_all(base)
    resolve = _Resolver(notes)
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    tags: Counter[str] = Counter()
    categories: Counter[str] = Counter()
    rel_types: Counter[str] = Counter()
    obs_total = 0
    for n in notes:
        ntags = _note_tags(n)
        tags.update(ntags)
        # 2026-10-24 (KB phase 2): facts grouped by their normalised category
        ncats = sorted({normalize_category(o.category) or o.category for o in n.observations})
        for o in n.observations:
            categories[normalize_category(o.category) or o.category] += 1
            tags.update(o.tags or [])
        obs_total += len(n.observations)
        stat = n.file_path.stat() if n.file_path else None
        nodes[n.permalink] = {
            "id": n.permalink, "title": n.title or n.name or n.permalink, "tags": ntags,
            "observations": len(n.observations), "relations": len(n.relations),
            "updated": _iso(n.updated_at) or (time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(stat.st_mtime)) if stat else None),
            "size": stat.st_size if stat else 0, "missing": False, "degree": 0,
            "preview": _body(n.content)[:240],
            "categories": ncats, "conflicts": 0,
        }
    # 2026-10-24 (KB phase 2): open conflicts per note (graph marker)
    from myclaw.knowledge.quality import conflict_counts

    for pl, count in conflict_counts(base).items():
        if pl in nodes:
            nodes[pl]["conflicts"] = count
    seen: set[tuple[str, str, str]] = set()
    for n in notes:
        for r in n.relations:
            target, found = resolve(r.target)
            if not found and target not in nodes:
                nodes[target] = {"id": target, "title": r.target, "tags": [], "observations": 0, "relations": 0,
                                 "updated": None, "size": 0, "missing": True, "degree": 0, "preview": "",
                                 "categories": [], "conflicts": 0}
            key = (n.permalink, target, r.relation_type)
            if key in seen or target == n.permalink:
                continue
            seen.add(key)
            rel_types[r.relation_type] += 1
            edge = {"source": n.permalink, "target": target, "type": r.relation_type}
            if getattr(r, "strength", 1) > 1:   # 2026-11-11: drawn thicker
                edge["strength"] = r.strength
            edges.append(edge)
            nodes[n.permalink]["degree"] += 1
            nodes[target]["degree"] += 1
    return {
        "base": base,
        "nodes": list(nodes.values()),
        "edges": edges,
        "stats": {"notes": len(notes), "observations": obs_total, "relations": len(edges),
                  "missing": sum(1 for x in nodes.values() if x["missing"]),
                  "orphans": sum(1 for x in nodes.values() if not x["missing"] and x["degree"] == 0),
                  "tags": len(tags)},
        "tags": [{"name": k, "count": v} for k, v in tags.most_common()],
        "categories": [{"name": k, "count": v} for k, v in categories.most_common()],
        "relation_types": [{"name": k, "count": v} for k, v in rel_types.most_common()],
    }


def _list_bases() -> dict[str, Any]:
    root = _root()
    out = []
    if root.exists():
        for d in sorted(root.iterdir()):
            if d.is_dir() and not d.name.startswith(".") and BASE_RE.match(d.name):
                out.append({"name": d.name, "notes": len(_iter_md(d))})
    if not any(b["name"] == "default" for b in out):
        out.insert(0, {"name": "default", "notes": 0})
    out.sort(key=lambda b: (b["name"] != "default", b["name"]))
    return {"bases": out}


@router.get("/api/knowledge/bases", dependencies=guard)
async def list_bases():
    return await asyncio.to_thread(_list_bases)


_graph_flights: dict[str, asyncio.Task[Any]] = {}
_graph_flights_lock = asyncio.Lock()
_graph_cache: dict[str, tuple[str, dict[str, Any]]] = {}
_graph_cache_lock = threading.Lock()


def _graph_signature(base: str) -> str:
    """Bounded metadata fingerprint for invalidating progressive graph pages."""
    digest = hashlib.sha256()
    files = _note_files(base)
    digest.update(str(len(files)).encode("ascii"))
    for path in files:
        try:
            stat = path.stat()
            digest.update(str(path).encode("utf-8", "replace"))
            digest.update(str(stat.st_mtime_ns).encode("ascii"))
            digest.update(str(stat.st_size).encode("ascii"))
        except OSError:
            digest.update(b"!missing")
    return digest.hexdigest()


def _cached_graph(base: str) -> dict[str, Any]:
    signature = _graph_signature(base)
    with _graph_cache_lock:
        cached = _graph_cache.get(base)
        if cached and cached[0] == signature:
            return cached[1]
    graph = build_graph(base)
    graph["revision"] = signature
    with _graph_cache_lock:
        _graph_cache[base] = (signature, graph)
        if len(_graph_cache) > 8:
            _graph_cache.pop(next(iter(_graph_cache)))
    return graph


def _index_graph_page(base: str, cursor: int, limit: int) -> dict[str, Any] | None:
    """Build one graph page from the SQLite index without reparsing the base.

    Large repositories can produce tens of thousands of Markdown notes. The
    legacy file-based graph builder still serves indexes that do not exist yet,
    but a paginated request must not make the first page wait for every file.
    """
    import sqlite3

    from myclaw.knowledge.health import db_path

    path = db_path(base)
    if not path.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
        con.row_factory = sqlite3.Row
        try:
            tables = {row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
            )}
            if not {"entities", "relations", "pending_relations"} <= tables:
                return None
            page_rows = con.execute(
                """
                SELECT e.id, e.name, e.permalink, e.title, e.updated_at,
                       e.size, e.entity_metadata, e.file_path,
                       (SELECT COUNT(*) FROM observations o WHERE o.entity_id = e.id) AS observations,
                       (SELECT COUNT(*) FROM relations r WHERE r.from_entity_id = e.id) AS outgoing,
                       (SELECT COUNT(*) FROM relations r WHERE r.to_entity_id = e.id) AS incoming,
                       (SELECT COUNT(*) FROM pending_relations p WHERE p.from_entity_id = e.id) AS pending,
                       f.body AS body
                FROM entities e
                LEFT JOIN notes_text_fts f ON f.rowid = e.id
                ORDER BY e.file_path, e.id
                LIMIT ? OFFSET ?
                """,
                (limit, cursor),
            ).fetchall()
            ids = [int(row["id"]) for row in page_rows]
            page_json = json.dumps(ids)
            categories: dict[int, set[str]] = {entity_id: set() for entity_id in ids}
            observation_tags: Counter[tuple[int, str]] = Counter()
            if ids:
                for row in con.execute(
                    """
                    SELECT o.entity_id, o.category_norm, o.category, o.tags
                    FROM observations o
                    JOIN json_each(?) page ON page.value = o.entity_id
                    """,
                    (page_json,),
                ):
                    category = str(row["category_norm"] or row["category"] or "").strip()
                    if category:
                        categories[int(row["entity_id"])].add(category)
                    try:
                        tags = json.loads(row["tags"] or "[]")
                    except (TypeError, ValueError, json.JSONDecodeError):
                        tags = []
                    for tag in tags if isinstance(tags, list) else []:
                        clean = str(tag).strip()
                        if clean:
                            observation_tags[(int(row["entity_id"]), clean)] += 1

            conflict_counts: dict[int, int] = {}
            if ids and "conflicts" in tables:
                try:
                    for row in con.execute(
                        """
                        SELECT e.id, COUNT(*) AS n
                        FROM conflicts c
                        JOIN entities e ON e.permalink = c.permalink
                        JOIN json_each(?) page ON page.value = e.id
                        WHERE c.status = 'open'
                        GROUP BY e.id
                        """,
                        (page_json,),
                    ):
                        conflict_counts[int(row["id"])] = int(row["n"])
                except sqlite3.Error:
                    pass

            edge_rows = []
            if ids:
                edge_rows = con.execute(
                    """
                    SELECT f.permalink AS source, t.permalink AS target,
                           r.relation_type AS type
                    FROM relations r
                    JOIN entities f ON f.id = r.from_entity_id
                    JOIN entities t ON t.id = r.to_entity_id
                    WHERE r.from_entity_id IN (SELECT value FROM json_each(?))
                       OR r.to_entity_id IN (SELECT value FROM json_each(?))
                    """,
                    (page_json, page_json),
                ).fetchall()
            edges = [
                {"source": str(row["source"]), "target": str(row["target"]),
                 "type": str(row["type"])}
                for row in edge_rows
            ]

            tag_counts: Counter[str] = Counter()
            relation_counts: Counter[str] = Counter()
            category_counts: Counter[str] = Counter()
            for (_entity_id, tag), count in observation_tags.items():
                tag_counts[tag] += count
            nodes = []
            for row in page_rows:
                entity_id = int(row["id"])
                try:
                    metadata = json.loads(row["entity_metadata"] or "{}")
                except (TypeError, ValueError, json.JSONDecodeError):
                    metadata = {}
                raw_tags = metadata.get("tags", []) if isinstance(metadata, dict) else []
                tags = [str(tag).strip() for tag in raw_tags if str(tag).strip()]
                tag_counts.update(tags)
                cats = sorted(categories.get(entity_id, set()))
                category_counts.update(cats)
                preview = str(row["body"] or "")[:240]
                degree = int(row["outgoing"] or 0) + int(row["incoming"] or 0) + int(row["pending"] or 0)
                nodes.append({
                    "id": str(row["permalink"]),
                    "title": str(row["title"] or row["name"] or row["permalink"]),
                    "tags": tags,
                    "observations": int(row["observations"] or 0),
                    "relations": int(row["outgoing"] or 0) + int(row["pending"] or 0),
                    "updated": str(row["updated_at"]) if row["updated_at"] else None,
                    "size": int(row["size"] or 0),
                    "missing": False,
                    "degree": degree,
                    "preview": preview,
                    "categories": cats,
                    "conflicts": conflict_counts.get(entity_id, 0),
                })
            relation_counts.update(str(edge["type"]) for edge in edges)

            notes = int(con.execute("SELECT COUNT(*) FROM entities").fetchone()[0])
            if notes == 0 and _note_files(base):
                return None
            observations = int(con.execute("SELECT COUNT(*) FROM observations").fetchone()[0])
            relations = int(con.execute("SELECT COUNT(*) FROM relations").fetchone()[0])
            pending = int(con.execute("SELECT COUNT(*) FROM pending_relations").fetchone()[0])
            orphans = int(con.execute(
                """
                SELECT COUNT(*)
                FROM entities e
                WHERE NOT EXISTS (SELECT 1 FROM relations r
                                  WHERE r.from_entity_id = e.id OR r.to_entity_id = e.id)
                  AND NOT EXISTS (SELECT 1 FROM pending_relations p
                                  WHERE p.from_entity_id = e.id)
                """
            ).fetchone()[0])
            snapshot_tags = 0
            try:
                from myclaw.knowledge.overview_cache import _read_snapshot

                snapshot = _read_snapshot(base)
                if snapshot:
                    snapshot_tags = int(snapshot.get("totals", {}).get("tags") or 0)
            except Exception:
                snapshot_tags = 0
            index_revision = 0
            if "knowledge_overview_state" in tables:
                revision_row = con.execute(
                    "SELECT revision FROM knowledge_overview_state WHERE base = ?",
                    (base,),
                ).fetchone()
                if revision_row:
                    index_revision = int(revision_row["revision"] or 0)
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Knowledge graph index is unavailable ({type(exc).__name__}). "
                   "Use Re-index, then try again.",
        ) from exc

    revision = hashlib.sha256(
        f"{index_revision}:{notes}:{observations}:{relations}:{pending}".encode("ascii")
    ).hexdigest()
    next_cursor = cursor + len(page_rows)
    return {
        "base": base,
        "revision": revision,
        "nodes": nodes,
        "edges": edges,
        "stats": {
            "notes": notes,
            "observations": observations,
            "relations": relations + pending,
            "missing": pending,
            "orphans": orphans,
            "tags": snapshot_tags or len(tag_counts),
        },
        "tags": [{"name": name, "count": count} for name, count in tag_counts.most_common()],
        "categories": [{"name": name, "count": count}
                       for name, count in category_counts.most_common()],
        "relation_types": [{"name": name, "count": count}
                           for name, count in relation_counts.most_common()],
        "facets_partial": True,
        "page": {
            "cursor": cursor,
            "next_cursor": next_cursor,
            "limit": limit,
            "total_nodes": notes,
            "truncated": next_cursor < notes,
        },
    }


def _tracked_graph_work(b: str, cursor: int, limit: int | None) -> dict[str, Any] | None:
    from myclaw.knowledge import workloads

    with workloads.run(
        "graph_page", b, trigger="web-ui", user_requested=True, foreground=True,
        work_units=max(1, limit or 1),
    ) as workload:
        if workload is None:  # Foreground work is never normally deferred.
            raise HTTPException(status_code=503, detail="Knowledge graph work is currently unavailable.")
        result = (
            _index_graph_page(b, cursor, limit)
            if limit is not None else _cached_graph(b)
        )
        if result is not None:
            workload.result = {"nodes": len(result.get("nodes") or [])}
            workload.update(nodes=len(result.get("nodes") or []), edges=len(result.get("edges") or []))
        return result


async def _graph_job(b: str) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(_tracked_graph_work, b, 0, None) or {}
    finally:
        async with _graph_flights_lock:
            if _graph_flights.get(b) is asyncio.current_task():
                _graph_flights.pop(b, None)


@router.get("/api/knowledge/graph", dependencies=guard)
async def graph(
    base: str | None = None,
    cursor: int = Query(0, ge=0),
    limit: int | None = Query(None, ge=100, le=5000),
):
    b = _base(base)
    if limit is not None:
        indexed = await asyncio.to_thread(_tracked_graph_work, b, cursor, limit)
        if indexed is not None:
            return indexed
    async with _graph_flights_lock:
        task = _graph_flights.get(b)
        if task is None:
            task = asyncio.create_task(_graph_job(b))
            _graph_flights[b] = task
    data = await asyncio.shield(task)
    if limit is None:
        return data
    nodes = data["nodes"]
    page = nodes[cursor:cursor + limit]
    ids = {node["id"] for node in page}
    # Include an edge on either incident page. The client de-duplicates it;
    # crossing-page links therefore appear as soon as either endpoint loads.
    edges = [
        edge for edge in data["edges"]
        if edge["source"] in ids or edge["target"] in ids
    ]
    next_cursor = cursor + len(page)
    return {
        **data,
        "nodes": page,
        "edges": edges,
        "tags": data["tags"] if cursor == 0 else [],
        "categories": data["categories"] if cursor == 0 else [],
        "relation_types": data["relation_types"] if cursor == 0 else [],
        "page": {
            "cursor": cursor,
            "next_cursor": next_cursor,
            "limit": limit,
            "total_nodes": len(nodes),
            "truncated": next_cursor < len(nodes),
        },
    }


def _note_file(base: str, permalink: str) -> Path:
    slug = _slug(permalink)
    if not slug or slug != permalink.lower():
        raise HTTPException(status_code=400, detail="Invalid note name.")
    d = _dir(base)
    for cand in (d / f"{permalink}.md", d / f"{slug}.md"):
        if cand.is_file():
            return cand
    # The file name can differ from the permalink in the frontmatter.
    from myclaw.knowledge.parser import parse_note

    for f in _iter_md(d):
        try:
            if parse_note(f).permalink == permalink:
                return f
        except Exception:
            continue
    raise HTTPException(status_code=404, detail="Note not found.")


def _jsonable(value: Any) -> Any:
    """Frontmatter values (dates…) as JSON-safe data."""
    try:
        return json.loads(json.dumps(value, default=str))
    except Exception:
        return {}


def _note_detail(base: str, permalink: str) -> dict[str, Any]:
    from myclaw.knowledge.parser import parse_note

    f = _note_file(base, permalink)
    n = parse_note(f)
    notes = _parse_all(base)
    resolve = _Resolver(notes)
    links = []
    for r in n.relations:
        target, found = resolve(r.target)
        links.append({"type": r.relation_type, "target": target, "label": r.target, "exists": found})
    backlinks = []
    for other in notes:
        if other.permalink == n.permalink:
            continue
        for r in other.relations:
            if resolve(r.target)[0] == n.permalink:
                backlinks.append({"type": r.relation_type, "source": other.permalink,
                                  "label": other.title or other.permalink})
    st = f.stat()
    try:  # 2026-10-24 (KB phase 2): open conflicts of this note
        from myclaw.knowledge.quality import list_conflicts

        conflicts = list_conflicts(base, permalink=n.permalink)
    except Exception as e:
        logger.debug("conflicts of %s unavailable: %s", n.permalink, e)
        conflicts = []
    return {
        "permalink": n.permalink, "title": n.title, "name": n.name, "tags": _note_tags(n),
        "content": n.content, "body": _body(n.content),
        "observations": [{"category": o.category, "content": o.content, "tags": o.tags or [],
                          # 2026-10-24 (KB phase 2): additive — fact source
                          "source": getattr(o, "provenance_path", None)} for o in n.observations],
        "links": links, "backlinks": backlinks,
        "created": _iso(n.created_at), "updated": _iso(n.updated_at),
        # 2026-10-23 (KB phase 0): additive — frontmatter aliases and other keys.
        "aliases": _aliases(n), "metadata": _jsonable(getattr(n, "metadata", None) or {}),
        "file": str(f), "size": st.st_size,
        "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
        "conflicts": conflicts,
    }


@router.get("/api/knowledge/note/{permalink}", dependencies=guard)
async def get_note(permalink: str, base: str | None = None):
    return await asyncio.to_thread(_note_detail, _base(base), permalink)


def _resync(base: str, f: Path) -> None:
    from myclaw.knowledge.db import KnowledgeDB
    from myclaw.knowledge.parser import parse_note
    from myclaw.knowledge.storage import get_file_metadata

    meta = get_file_metadata(f)
    with KnowledgeDB(base) as db:
        db.sync_entity_from_note(parse_note(f), checksum=meta["checksum"], mtime=meta["mtime"], size=meta["size"])


class NewNote(BaseModel):
    name: str
    title: str = ""
    tags: list[str] = []
    content: str = ""


def _validate_note_content(
    content: str,
    *,
    fallback_title: str,
    fallback_file: Path,
    tags: list[str] | None = None,
    title: str | None = None,
):
    """Validate API note input while leaving valid raw Markdown untouched."""
    from myclaw.knowledge.parser import FRONTMATTER_PATTERN, parse_note_text
    from myclaw.knowledge.validation import (
        MAX_CONTENT_BYTES,
        NoteValidationError,
        normalize_note_input,
    )

    if len(content.encode("utf-8")) > MAX_CONTENT_BYTES:
        raise HTTPException(
            status_code=413,
            detail=(
                f"content is too large ({len(content.encode('utf-8'))} UTF-8 bytes); "
                f"the maximum is {MAX_CONTENT_BYTES}. Shorten content and try again."
            ),
        )

    text = content.lstrip()
    raw_note = bool(re.match(r"^---[ \t]*(?:\r?\n|\Z)", text))
    if raw_note and not FRONTMATTER_PATTERN.match(text):
        raise HTTPException(
            status_code=400,
            detail=(
                "The raw note has malformed frontmatter. Start it with '---', "
                "then put a closing '---' on its own line."
            ),
        )
    if raw_note:
        import yaml

        try:
            frontmatter = yaml.safe_load(FRONTMATTER_PATTERN.match(text).group(1))
        except yaml.YAMLError as exc:
            raise HTTPException(
                status_code=400,
                detail=(
                    "The raw note has malformed YAML frontmatter. Check quoted values, "
                    "lists, and indentation, then try again."
                ),
            ) from exc
        if frontmatter is not None and not isinstance(frontmatter, dict):
            raise HTTPException(
                status_code=400,
                detail="The raw note's frontmatter must be a mapping of field names to values.",
            )

    parsed = parse_note_text(content, fallback_file)
    combined_tags = list(parsed.tags if raw_note else [])
    combined_tags.extend(tags or [])
    try:
        return normalize_note_input(
            title=title if title is not None else (parsed.title if raw_note else fallback_title),
            content=content,
            tags=combined_tags,
            observations=parsed.observations,
            relations=parsed.relations,
            strict=True,
        ), raw_note
    except NoteValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/knowledge/note", dependencies=guard)
async def create_note(req: NewNote, base: str | None = None):
    from myclaw.knowledge.storage import write_note

    b = _base(base)
    slug = _slug(req.name)
    if not slug:
        raise HTTPException(status_code=400, detail="Give the note a name (letters or digits).")
    if (_dir(b) / f"{slug}.md").exists():
        raise HTTPException(status_code=409, detail=f"A note called '{slug}' already exists.")
    validated, raw_note = _validate_note_content(
        req.content,
        fallback_title=req.name.strip(),
        fallback_file=_dir(b) / f"{slug}.md",
        tags=req.tags,
        title=req.title.strip() or None,
    )
    content = req.content if raw_note else validated.content
    if not raw_note:
        title = validated.title
        tag_line = f"tags: [{', '.join(json.dumps(t) for t in validated.tags)}]\n" if validated.tags else ""
        content = f"---\ntitle: {json.dumps(title)}\npermalink: {slug}\n{tag_line}---\n\n# {title}\n\n{content}\n"
    permalink = await asyncio.to_thread(
        write_note,
        slug,
        validated.title if req.title.strip() else (None if raw_note else validated.title),
        None,
        None,
        validated.tags if (req.tags and raw_note) else (None if raw_note else validated.tags),
        b,
        content,
    )
    return await asyncio.to_thread(_note_detail, b, permalink)


class NoteContent(BaseModel):
    content: str


@router.put("/api/knowledge/note/{permalink}", dependencies=guard)
async def save_note(permalink: str, req: NoteContent, base: str | None = None):
    b = _base(base)
    f = _note_file(b, permalink)
    _validate_note_content(
        req.content,
        fallback_title=f.stem,
        fallback_file=f,
    )
    from myclaw.knowledge.storage import _clear_pending_marker, _mark_pending_index
    from myclaw.knowledge.watch import remember_self_write

    # 2026-10-25 (KB phase 6): not a change by hand; 2026-10-27 (review): the
    # exact bytes written (binary — no newline translation on Windows)
    data = req.content.encode("utf-8")
    remember_self_write(f, data)
    pending_marker = _mark_pending_index(f, _dir(b), b, req.content)
    f.write_bytes(data)
    await asyncio.to_thread(_resync, b, f)
    _clear_pending_marker(pending_marker)
    return await asyncio.to_thread(_note_detail, b, permalink)


@router.delete("/api/knowledge/note/{permalink}", dependencies=guard)
async def remove_note(permalink: str, base: str | None = None):
    """Move the note into <base>/.trash (nothing is deleted for good)."""
    from myclaw.knowledge.db import KnowledgeDB

    b = _base(base)
    f = _note_file(b, permalink)
    trash = f.parent / ".trash"
    trash.mkdir(exist_ok=True)
    dest = trash / f"{f.stem}-{time.strftime('%Y%m%d-%H%M%S')}.md"
    from myclaw.knowledge.watch import remember_self_write

    remember_self_write(f, None)  # 2026-10-25 (KB phase 6)
    shutil.move(str(f), dest)
    with KnowledgeDB(b) as db:
        db.delete_entity(permalink)
    return {"ok": True, "moved_to": str(dest)}


@router.get("/api/knowledge/search", dependencies=guard)
async def search(q: str, base: str | None = None, limit: int = 30, mode: str = "auto"):
    """Search words, meaning, graph relations, and time concurrently.

    ``mode`` is retained for old clients but no longer disables a strategy.
    """
    from myclaw.knowledge import semantic
    from myclaw.knowledge.recall import parallel_recall

    b = _base(base)
    q = (q or "").strip()
    if semantic.normalise_mode(mode) is None:
        raise HTTPException(status_code=400, detail="mode must be auto, fts, semantic or hybrid.")
    if not q:
        return {"results": [], "mode": "parallel-hybrid", "note": None, "partial": False,
                "strategies": {}, "strategies_by_note": {}}
    from myclaw.knowledge.health import db_path
    if not db_path(b).exists():
        from myclaw.knowledge.sync import sync_knowledge

        await asyncio.to_thread(sync_knowledge, b)
    info: dict[str, Any] = {}
    try:
        notes = await asyncio.to_thread(
            parallel_recall, q, b, max(1, min(limit, 100)), info, True)
    except Exception as e:
        logger.exception("Four-way knowledge recall failed")
        raise HTTPException(
            status_code=503,
            detail="Knowledge search could not run. Check the Knowledge Doctor and try again.",
        ) from e
    status = info.get("strategies", {})
    issues = [
        f"{name}: {detail.get('fallback') or status.get(name, 'unavailable')}"
        for name, detail in info.get("strategy_details", {}).items()
        if detail.get("fallback")
    ]
    issues.extend(
        f"{name}: {value}"
        for name, value in status.items()
        if value != "ok" and not any(item.startswith(f"{name}:") for item in issues)
    )
    note = None
    if info.get("partial"):
        note = "Partial results; some strategies were unavailable: " + "; ".join(issues)
    return {
        "results": [n.permalink for n in notes],
        "mode": "parallel-hybrid",
        "note": note,
        "partial": bool(info.get("partial")),
        "strategies": status,
        "strategies_by_note": info.get("strategies_by_note", {}),
    }


class EnrichRequest(BaseModel):
    limit: int = 10


@router.post("/api/knowledge/enrich", dependencies=guard)
async def enrich(req: EnrichRequest, base: str | None = None):
    """Add tags, facts and links to notes that have none (default model; text unchanged).

    Works in small batches (rate limits of free models); stops at the first
    model error. Returns what was done and how many notes are still plain.
    """
    from myclaw.config import load_config
    from myclaw.knowledge.extract import enrich_note, needs_structure
    from myclaw.llm_errors import describe_llm_error

    b = _base(base)
    notes = [n for n in await asyncio.to_thread(_parse_all, b) if needs_structure(n)]
    limit = max(1, min(int(req.limit or 10), 25))
    cfg = load_config()
    done, failed, stopped = [], [], ""
    for n in notes[:limit]:
        try:
            r = await enrich_note(cfg, b, n.permalink)
        except Exception as e:
            stopped = describe_llm_error(e)
            break
        (done if r.get("ok") else failed).append(r)
    left = len(notes) - len(done)
    return {"enriched": done, "failed": failed, "remaining": left, "stopped": stopped,
            "facts": sum(r.get("facts", 0) for r in done), "links": sum(r.get("links", 0) for r in done)}


@router.post("/api/knowledge/sync", dependencies=guard)
async def sync(base: str | None = None):
    from myclaw.knowledge.sync import sync_knowledge

    b = _base(base)
    try:
        stats = await asyncio.to_thread(sync_knowledge, b, True)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Sync failed: {str(e)[:300]}")
    return {"ok": True, "stats": stats}


# ── Quality layer (KB phase 2, 2026-10-24) ───────────────────────────────────

@router.get("/api/knowledge/conflicts", dependencies=guard)
async def conflicts(base: str | None = None, permalink: str = "", status: str = "open"):
    from myclaw.knowledge.quality import list_conflicts

    if status not in ("open", "dismissed", "resolved", ""):
        raise HTTPException(status_code=400, detail="status must be open, dismissed, resolved or empty.")
    items = await asyncio.to_thread(list_conflicts, _base(base), (permalink or "").strip(), status)
    return {"conflicts": items}


class ConflictResolution(BaseModel):
    keep: str


@router.post("/api/knowledge/conflicts/{conflict_id}", dependencies=guard)
async def resolve_conflict(req: ConflictResolution, base: str | None = None,
                           conflict_id: int = PathParam(..., ge=1, le=2 ** 63 - 1)):
    from myclaw.knowledge.quality import resolve_conflict as _resolve

    try:
        return await asyncio.to_thread(_resolve, _base(base), conflict_id, req.keep)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


class AIResolveRequest(BaseModel):
    limit: int = Field(10, ge=1, le=10)
    kinds: list[str] = ["conflicts", "duplicates"]
    parallel: bool = True   # 2026-11-29: duplicate pairs reviewed several at a time


class AIResolveApply(BaseModel):
    proposals: list[dict[str, Any]]


@router.post("/api/knowledge/ai-resolve/propose", dependencies=guard)
async def ai_resolve_propose(req: AIResolveRequest, base: str | None = None):
    """The model's choice for up to 10 open conflicts / duplicate pairs (changes nothing)."""
    from myclaw.config import load_config
    from myclaw.knowledge.ai_resolve import propose, propose_duplicates_parallel

    kinds = tuple(k for k in req.kinds if k in ("conflicts", "duplicates")) or ("conflicts", "duplicates")
    cfg = load_config()
    if req.parallel and kinds == ("duplicates",):
        return await propose_duplicates_parallel(cfg, _base(base), limit=req.limit)
    return await propose(cfg, _base(base), req.limit, kinds)


@router.post("/api/knowledge/ai-resolve/apply", dependencies=guard)
async def ai_resolve_apply(req: AIResolveApply, base: str | None = None):
    """Apply approved proposals (same actions as the manual buttons; previous versions in .trash)."""
    from myclaw.knowledge.ai_resolve import apply

    return await asyncio.to_thread(apply, _base(base), req.proposals[:50])


class EvaluateRequest(BaseModel):
    count: Literal[1, 10, 100] = 10
    mode: Literal["rules", "ai"] = "rules"


class EvaluateFixes(BaseModel):
    fixes: list[dict[str, Any]]


@router.post("/api/knowledge/evaluate", dependencies=guard)
async def evaluate(req: EvaluateRequest, base: str | None = None):
    """Check the next 1 / 10 / 100 notes in the background (rules, or rules + the default model)."""
    from myclaw.config import load_config
    from myclaw.knowledge import evaluate as ev

    started = ev.start(load_config(), _base(base), req.count, req.mode)
    return {"started": started, "run": ev.run_state(_base(base))}


@router.get("/api/knowledge/evaluate/status", dependencies=guard)
async def evaluate_status(base: str | None = None):
    from myclaw.knowledge import evaluate as ev

    b = _base(base)
    return {**await asyncio.to_thread(ev.results, b), "run": ev.run_state(b), "options": dict(ev._OPTIONS)}


@router.post("/api/knowledge/evaluate/apply", dependencies=guard)
async def evaluate_apply(req: EvaluateFixes, base: str | None = None):
    """Apply chosen fixes (previous versions in .trash); the notes are checked again."""
    from myclaw.knowledge import evaluate as ev

    return await asyncio.to_thread(ev.apply_fixes, _base(base), req.fixes[:500])


@router.get("/api/knowledge/categories", dependencies=guard)
async def categories(base: str | None = None):
    from myclaw.knowledge.quality import list_categories

    return await asyncio.to_thread(list_categories, _base(base))


class CategoryMerge(BaseModel):
    from_: str = Field(alias="from")
    to: str
    dry_run: bool = True

    model_config = {"populate_by_name": True}


@router.post("/api/knowledge/categories/merge", dependencies=guard)
async def merge_categories(req: CategoryMerge, base: str | None = None):
    from myclaw.knowledge.quality import merge_category

    try:
        return await asyncio.to_thread(merge_category, _base(base), req.from_, req.to, req.dry_run)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/knowledge/duplicates", dependencies=guard)
async def duplicates(base: str | None = None, limit: int = Query(100, ge=1, le=500),
                     evidence: bool = True):
    from myclaw.knowledge.quality import find_duplicates
    from myclaw.knowledge import workloads

    b = _base(base)

    def find() -> dict[str, Any]:
        with workloads.run(
            "duplicate_scan", b, trigger="web-ui", user_requested=True,
            foreground=True, work_units=limit,
        ) as workload:
            if workload is None:
                raise HTTPException(status_code=503, detail="Duplicate scan is currently unavailable.")
            result = find_duplicates(b, None, limit, True, 20.0, evidence)
            workload.result = {"pairs": len(result.get("pairs") or []), "partial": result.get("partial")}
            workload.update(pairs=len(result.get("pairs") or []), partial=result.get("partial"))
            return result

    # 2026-10-24 (KB phase 2 review): {"pairs", "partial", "message"}; at most ~20 s
    return await asyncio.to_thread(find)


class NoteMerge(BaseModel):
    keep: str
    drop: str
    dry_run: bool = True
    source_checksums: dict[str, str] | None = None


@router.post("/api/knowledge/merge", dependencies=guard)
async def merge(req: NoteMerge, base: str | None = None):
    from myclaw.knowledge.quality import merge_notes

    try:
        return await asyncio.to_thread(
            merge_notes, _base(base), req.keep, req.drop, req.dry_run, None,
            {"rationale": "User approved the merge preview",
             "source_checksums": req.source_checksums or {}},
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/api/knowledge/merge-operations", dependencies=guard)
async def merge_operations(base: str | None = None):
    from myclaw.knowledge.merge_journal import list_operations

    return {"operations": await asyncio.to_thread(list_operations, _base(base))}


@router.post("/api/knowledge/merge-operations/{operation_id}/rollback", dependencies=guard)
async def rollback_merge(operation_id: str, base: str | None = None):
    from myclaw.knowledge.merge_journal import rollback_merge as rollback

    try:
        return await asyncio.to_thread(rollback, _base(base), operation_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/api/knowledge/merge-operations/{operation_id}/recover", dependencies=guard)
async def recover_merge(operation_id: str, base: str | None = None):
    from myclaw.knowledge.merge_journal import recover_operation

    try:
        return await asyncio.to_thread(recover_operation, _base(base), operation_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
