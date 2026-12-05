"""Full-source context for wiki page generation.

A wiki page is planned around a list of ``relevant_files`` and its prompt
tells the model it has "the full content of these files". Until now it never
did: the backend sent only the top-20 RAG chunks for the page title, retrieved
from the WHOLE repository and then post-filtered to the page's files, so a
page about six files typically saw three to five 500-word fragments of them.
That is the main reason pages came out shallow, cited files the model had
barely seen, or filled gaps with invented details.

``build_page_file_context`` reads the page's files straight from the local
clone, with line numbers (so citations like ``file.py:40-72`` are real), and
fits them into a token budget derived from the model's context window by
water-filling: small files are included whole, large ones share what is left
and are cut at a line boundary with an explicit marker. The RAG chunks are
still appended afterwards for whatever did not fit and for cross-file context.
"""

from __future__ import annotations

import logging
import os
from typing import Callable, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Fraction of the context window the page's source files may use; the rest is
# for the prompt itself, RAG chunks and the generated page.
PAGE_CONTEXT_FRACTION = 0.45
# Even 1M-token models don't need more than this for one page; keeps cost and
# latency sane on huge windows.
PAGE_CONTEXT_MAX_TOKENS = 60_000
# Below this there is no point: the RAG chunks alone are a better use of it.
PAGE_CONTEXT_MIN_TOKENS = 1_500
_MAX_FILE_BYTES = 2 * 1024 * 1024
_CHARS_PER_TOKEN = 3.6  # code averages ~3.5-4 chars/token; err on the safe side


def _safe_path(root: str, rel: str) -> Optional[str]:
    rel = (rel or "").strip().lstrip("/\\")
    if not rel or "\x00" in rel:
        return None
    root_real = os.path.realpath(root)
    full = os.path.realpath(os.path.join(root_real, rel))
    if full != root_real and not full.startswith(root_real + os.sep):
        return None  # path traversal / symlink out of the clone
    return full if os.path.isfile(full) else None


def _read_text(path: str) -> Optional[str]:
    try:
        if os.path.getsize(path) > _MAX_FILE_BYTES:
            return None
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    if b"\x00" in raw[:8192]:
        return None  # binary
    return raw.decode("utf-8", errors="replace")


def _numbered(text: str, max_chars: int) -> Tuple[str, bool, int]:
    """Line-numbered text cut at a line boundary within ``max_chars``.
    Returns (text, truncated, lines_included)."""
    lines = text.splitlines()
    width = len(str(len(lines))) if lines else 1
    out: List[str] = []
    size = 0
    for i, line in enumerate(lines, 1):
        row = f"{i:>{width}}| {line}"
        if size + len(row) + 1 > max_chars and out:
            return "\n".join(out), True, i - 1
        out.append(row)
        size += len(row) + 1
    return "\n".join(out), False, len(lines)


def build_page_file_context(
    repo_dir: str,
    file_paths: Iterable[str],
    budget_tokens: int,
    count_tokens: Optional[Callable[[str], int]] = None,
) -> Tuple[str, List[str], List[str]]:
    """Returns (context_text, fully_included_paths, partially_included_paths).

    ``count_tokens`` is only used to double-check the final size; allocation
    works in characters for speed.
    """
    if not repo_dir or not os.path.isdir(repo_dir) or budget_tokens < PAGE_CONTEXT_MIN_TOKENS:
        return "", [], []
    files: List[Tuple[str, str]] = []
    seen = set()
    for rel in file_paths:
        if rel in seen:
            continue
        seen.add(rel)
        full = _safe_path(repo_dir, rel)
        text = _read_text(full) if full else None
        if text is not None and text.strip():
            files.append((rel, text))
    if not files:
        return "", [], []

    budget_chars = int(budget_tokens * _CHARS_PER_TOKEN)
    # overhead of line-number prefixes (~7 chars/line) + headers
    sizes = {rel: len(text) + 7 * (text.count("\n") + 1) + 80 for rel, text in files}
    alloc = {}
    remaining = budget_chars
    pending = sorted(files, key=lambda f: sizes[f[0]])
    while pending:
        share = remaining // len(pending)
        rel, _text = pending[0]
        if sizes[rel] <= share:
            alloc[rel] = sizes[rel]
            remaining -= sizes[rel]
            pending.pop(0)
        else:
            for rel2, _t in pending:
                alloc[rel2] = share
            pending = []

    parts: List[str] = []
    full_paths: List[str] = []
    partial: List[str] = []
    for rel, text in files:  # keep the planner's order
        cap = alloc.get(rel, 0) - 80
        if cap < min(400, sizes[rel] - 80):  # too little room for a useful excerpt
            partial.append(rel)
            continue
        body, truncated, n = _numbered(text, cap)
        total_lines = len(text.splitlines())
        header = f"## File: {rel}" + (f" (lines 1-{n} of {total_lines}; rest not shown)" if truncated else f" ({total_lines} lines, complete)")
        parts.append(f"{header}\n```\n{body}\n```")
        (partial if truncated else full_paths).append(rel)
    context = "\n\n".join(parts)
    if count_tokens is not None:
        try:
            used = count_tokens(context)
            if used > budget_tokens * 1.15:
                # tokenizer disagrees with the char estimate (very dense text):
                # shrink proportionally once
                ratio = budget_tokens / max(used, 1)
                return build_page_file_context(repo_dir, [p for p, _ in files], int(budget_tokens * ratio * 0.95), None)
        except Exception:  # noqa: BLE001 - counting is only a safety net
            pass
    return context, full_paths, partial


def page_context_budget(context_window: int, prompt_tokens: int) -> int:
    budget = int(context_window * PAGE_CONTEXT_FRACTION) - prompt_tokens
    return max(0, min(budget, PAGE_CONTEXT_MAX_TOKENS))


def augment_page_context(
    *,
    filter_file_paths,
    request_rag,
    retrieved_documents,
    query: str,
    context_text: str,
    provider: str,
    model: Optional[str],
) -> str:
    """Used by both chat transports for wiki page requests (those that carry
    ``filter_file_paths``): puts the page's own files, in full where they fit,
    in front of the RAG chunks, and drops RAG chunks of files already shown
    complete. Returns ``context_text`` unchanged on any problem."""
    if not filter_file_paths:
        return context_text
    try:
        from api.config import get_model_config
        from api.context_budget import resolve_context_window
        from api.data_pipeline import count_tokens

        repo_paths = getattr(getattr(request_rag, "db_manager", None), "repo_paths", None) or {}
        repo_dir = repo_paths.get("save_repo_dir")
        if not repo_dir:
            return context_text
        window = resolve_context_window(provider, get_model_config(provider, model)["model_kwargs"])
        budget = page_context_budget(window, count_tokens(query, embedder_type=provider))
        files_text, complete, partial = build_page_file_context(
            repo_dir, list(filter_file_paths), budget,
            count_tokens=lambda t: count_tokens(t, embedder_type=provider),
        )
        if not files_text:
            return context_text
        logger.info("Page context: %d file(s) complete, %d partial, budget %d tokens (window %d)",
                    len(complete), len(partial), budget, window)
        rag_parts = []
        complete_set = set(complete)
        docs = (retrieved_documents[0].documents if retrieved_documents and retrieved_documents[0].documents else [])
        by_file = {}
        for doc in docs:
            fp = (getattr(doc, "meta_data", None) or {}).get("file_path", "unknown")
            if fp not in complete_set:
                by_file.setdefault(fp, []).append(doc.text)
        for fp, texts in by_file.items():
            rag_parts.append(f"## File Path: {fp} (excerpts)\n\n" + "\n\n".join(texts))
        out = ("# Source files of this page (with line numbers)\n\n" + files_text)
        if rag_parts:
            out += "\n\n" + "-" * 10 + "\n\n# Related excerpts (semantic search)\n\n" + "\n\n".join(rag_parts)
        return out
    except Exception as exc:  # noqa: BLE001 - never break a page over extra context
        logger.warning("Page file context skipped (non-fatal): %s", exc)
        return context_text
