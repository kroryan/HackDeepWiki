"""Portable Engraphis memory for the .hdwreader bundle.

Export: the wiki release's workspace (``{owner}_{repo}_v{N}``) and the repo's
evolution workspace (``{owner}_{repo}_evolution``) through Engraphis's own
``export_workspace`` (full bi-temporal dump), plus the memory links between the
exported memories. Written as ``engraphis/memory.json`` inside the bundle.

Import: re-creates the memories under the imported wiki's identity and
version, and re-draws the links between them. Only memories that are current
(not superseded or expired) and approved for recall are restored; pending or
quarantined records stay out, exactly as Engraphis would keep them out of
prompts. Records the import regenerates by itself -- the imported release's
own wiki pages, overview and release marker, written when the wiki is saved --
are skipped so they are not duplicated.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

from api.memory.workspaces import workspace_for_evolution, workspace_for_version

logger = logging.getLogger(__name__)

FORMAT = "hackdeepwiki-engraphis/1"
# Kinds written again when the imported wiki is saved (record_wiki_content /
# record_wiki_release for the new version).
_REGENERATED_KINDS = {"wiki_page", "wiki_overview"}
_MAX_MEMORIES = 20000


def _json(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str) and value:
        try:
            return json.loads(value)
        except ValueError:
            return default
    return default


def export_memory(owner: str, repo: str, version: Optional[int]) -> Optional[dict]:
    """Engraphis memory of one wiki release (and its repo's evolution), or None
    when Engraphis is unavailable or holds nothing for it."""
    from api import engraphis_integration as eng

    svc = eng.get_service()
    if svc is None or not owner or not repo:
        return None
    names = {
        "version": workspace_for_version(owner, repo, version),
        "evolution": workspace_for_evolution(owner, repo),
    }
    workspaces: dict[str, Any] = {}
    ids: set[str] = set()
    with eng._LOCK:
        for role, name in names.items():
            try:
                dump = svc.export_workspace(workspace=name)
            except Exception as exc:  # noqa: BLE001 - a missing workspace is normal
                logger.debug("Engraphis export of %s skipped: %s", name, exc)
                continue
            if dump.get("memories"):
                workspaces[role] = dump
                ids.update(str(m.get("id")) for m in dump["memories"])
        links: list[dict] = []
        if ids:
            rows = svc.store.conn.execute(
                "SELECT a, b, relation, layer, reason, created_at FROM mem_links"
            ).fetchall()
            links = [dict(r) for r in rows if r["a"] in ids and r["b"] in ids]
    if not workspaces:
        return None
    return {
        "format": FORMAT,
        "source": {"owner": owner, "repo": repo, "version": version},
        "workspaces": workspaces,
        "links": links,
    }


def summary(bundle: Optional[dict]) -> dict:
    """Counts for the manifest / API responses."""
    if not isinstance(bundle, dict):
        return {}
    out = {role: len((dump or {}).get("memories") or [])
           for role, dump in (bundle.get("workspaces") or {}).items()}
    out["links"] = len(bundle.get("links") or [])
    return out


def _restorable(memory: dict, skip_version: Optional[int]) -> bool:
    if memory.get("expired_at") or memory.get("valid_to"):
        return False  # superseded / no longer valid: history, not current memory
    try:
        from engraphis.core.poisoning import provenance_is_approved
        if not provenance_is_approved(_json(memory.get("provenance"), {})):
            return False
    except ImportError:
        pass
    meta = _json(memory.get("metadata"), {})
    kind = meta.get("kind") if isinstance(meta, dict) else None
    if kind in _REGENERATED_KINDS:
        return False
    if kind == "wiki_release" and meta.get("version") == skip_version:
        return False
    return bool(str(memory.get("content") or "").strip())


def import_memory(bundle: dict, owner: str, repo: str, version: int) -> dict:
    """Restore an exported memory bundle under a (new) wiki identity."""
    from api import engraphis_integration as eng

    if not isinstance(bundle, dict) or bundle.get("format") != FORMAT:
        return {"restored": 0, "linked": 0, "error": "unsupported memory format"}
    if eng.get_service() is None:
        return {"restored": 0, "linked": 0, "error": "engraphis unavailable"}
    source = bundle.get("source") or {}
    skip_version = source.get("version")
    targets = {
        "version": workspace_for_version(owner, repo, version),
        "evolution": workspace_for_evolution(owner, repo),
    }
    id_map: dict[str, tuple[str, str]] = {}
    restored = 0
    budget = _MAX_MEMORIES
    for role, dump in (bundle.get("workspaces") or {}).items():
        workspace = targets.get(role)
        if not workspace or not isinstance(dump, dict):
            continue
        eng.ensure_workspace(
            workspace,
            f"Memory of {owner}/{repo} wiki release v{version} (imported)"
            if role == "version" else
            f"Evolution of the {owner}/{repo} wiki across releases (imported)",
        )
        for memory in dump.get("memories") or []:
            if budget <= 0:
                break
            if not isinstance(memory, dict) or not _restorable(memory, skip_version):
                continue
            budget -= 1
            meta = _json(memory.get("metadata"), {})
            meta = dict(meta) if isinstance(meta, dict) else {}
            meta.pop("provenance", None)  # Engraphis stamps its own on write
            meta["imported_from"] = {
                "owner": source.get("owner"), "repo": source.get("repo"),
                "version": skip_version, "memory_id": memory.get("id"),
            }
            origin = meta.pop("origin", None) or "import"
            result = eng.remember_detailed(
                workspace, str(memory.get("content")),
                mtype=str(memory.get("mtype") or "semantic"),
                title=str(memory.get("title") or ""),
                source=origin, metadata=meta,
            )
            if result.get("id"):
                id_map[str(memory.get("id"))] = (workspace, result["id"])
                restored += 1
    linked = 0
    for link in bundle.get("links") or []:
        a = id_map.get(str(link.get("a")))
        b = id_map.get(str(link.get("b")))
        if not a or not b or a[0] != b[0] or a[1] == b[1]:
            continue
        if eng.link(a[0], a[1], b[1], relation=str(link.get("relation") or "related"),
                    reason=str(link.get("reason") or "")):
            linked += 1
    logger.info("Engraphis: imported %d memories and %d links for %s/%s v%s",
                restored, linked, owner, repo, version)
    return {"restored": restored, "linked": linked, "error": ""}
