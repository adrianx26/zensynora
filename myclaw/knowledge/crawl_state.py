"""Durable state for URL/file assimilation crawls."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .storage import get_knowledge_dir


def _folder(base: str) -> Path:
    path = get_knowledge_dir(base) / ".assimilation"
    path.mkdir(parents=True, exist_ok=True)
    return path


def crawl_id(source: str) -> str:
    return hashlib.sha256(source.encode("utf-8", "replace")).hexdigest()[:24]


def load(base: str, source: str) -> Optional[Dict[str, Any]]:
    path = _folder(base) / f"{crawl_id(source)}.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def save(base: str, source: str, depth: int, levels: List[Dict[str, Any]],
         status: str) -> Dict[str, Any]:
    previous = load(base, source) or {}
    now = datetime.now(timezone.utc).isoformat()
    history = list(previous.get("history") or [])
    history.append({
        "date": now,
        "depth": int(depth),
        "status": status,
        "levels": levels,
    })
    data = {
        "id": crawl_id(source),
        "source": source,
        "created": previous.get("created") or now,
        "updated": now,
        "depth": int(depth),
        "status": status,
        "levels": levels,
        "history": history,
    }
    folder = _folder(base)
    target = folder / f"{data['id']}.json"
    fd, temporary = tempfile.mkstemp(prefix=f".{data['id']}.", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return data


def list_manifests(base: str) -> List[Dict[str, Any]]:
    manifests: List[Dict[str, Any]] = []
    for path in sorted(_folder(base).glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            manifests.append(data)
    return sorted(manifests, key=lambda item: str(item.get("updated") or ""), reverse=True)
