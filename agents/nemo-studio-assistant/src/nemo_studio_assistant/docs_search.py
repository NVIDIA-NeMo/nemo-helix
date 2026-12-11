# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Keyword search over the NeMo Helix documentation bundled with the assistant."""

import difflib
import json
import math
import os
import re
from collections import Counter
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from nemo_helix_ext.cli.commands.docs import _find_docs_root

DOCS_DIR_ENV = "NEMO_STUDIO_ASSISTANT_DOCS_DIR"
DOC_SUFFIXES = (".md", ".mdx")
DEFAULT_LIMIT = 5
MAX_LIMIT = 10
SNIPPET_CHARS = 700
_TITLE_WEIGHT = 3.0
# A query term with no exact match falls back to the closest indexed term at or above this similarity.
_FUZZY_CUTOFF = 0.85
# Fuzzy matches score below exact ones so a typo never outranks the spelled-correctly match.
_FUZZY_WEIGHT = 0.6
_STOPWORDS = frozenset(
    "a an and are as at be by can do does for from how i in is it my of on or so that the this to use "
    "using what when where which why with you your".split()
)
_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_WORD_PART_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
_FENCE_RE = re.compile(r"^(```|~~~).*?^\1[ \t]*$", re.MULTILINE | re.DOTALL)
_FRONTMATTER_RE = re.compile(r"\A---\n(?P<body>.*?)\n---\n", re.DOTALL)
_TITLE_RE = re.compile(r"^title:\s*(?P<title>.+)$", re.MULTILINE)
_HEADING_RE = re.compile(r"^(#{1,3})\s+(?P<heading>.+?)\s*#*\s*$", re.MULTILINE)
_MARKUP_LINE_RE = re.compile(r"^\s*(?:import\s.+from\s.+|export\s.+|<[^>]*>\s*)$", re.MULTILINE)


@dataclass(frozen=True)
class DocSection:
    path: str
    title: str
    heading: str
    text: str


def _word_variants(word: str) -> list[str]:
    """Return ``word`` plus its hyphen, underscore, and CamelCase parts and their concatenation.

    This lets "fine tuning" match "fine-tuning" and "virtual model" match "VirtualModel".
    """
    parts = _WORD_PART_RE.findall(word)
    lowered = word.lower()
    if len(parts) < 2:
        return [lowered]
    joined = "".join(parts).lower()
    return [lowered, *([joined] if joined != lowered else []), *(part.lower() for part in parts)]


def _tokens(text: str) -> list[str]:
    return [
        token
        for word in _WORD_RE.findall(text)
        for token in _word_variants(word)
        if token not in _STOPWORDS and len(token) > 1
    ]


def docs_dir() -> Path | None:
    """Return the documentation root: an explicit override, else the docs bundled with nemo-helix.

    ``_find_docs_root`` checks ``NHX_DOCS_ROOT``, then the ``docs/`` shipped inside the installed
    ``nemo_helix_ext`` package, then a repository checkout. The same docs back ``nemo docs``.
    """
    configured = os.environ.get(DOCS_DIR_ENV)
    if configured:
        return Path(configured) if Path(configured).is_dir() else None
    return _find_docs_root()


def _split_sections(relative_path: str, content: str) -> list[DocSection]:
    frontmatter = _FRONTMATTER_RE.match(content)
    title = relative_path
    if frontmatter:
        title_match = _TITLE_RE.search(frontmatter.group("body"))
        if title_match:
            title = title_match.group("title").strip().strip("\"'") or relative_path
        content = content[frontmatter.end() :]
    content = _MARKUP_LINE_RE.sub("", content)

    sections: list[DocSection] = []
    fences = [match.span() for match in _FENCE_RE.finditer(content)]
    heading = title
    start = 0
    for match in _HEADING_RE.finditer(content):
        if any(fence_start <= match.start() < fence_end for fence_start, fence_end in fences):
            continue
        text = content[start : match.start()].strip()
        if text:
            sections.append(DocSection(relative_path, title, heading, text))
        heading = match.group("heading").strip()
        start = match.end()
    text = content[start:].strip()
    if text:
        sections.append(DocSection(relative_path, title, heading, text))
    return sections


@cache
def _load_index(root: Path) -> tuple[tuple[DocSection, ...], tuple[Counter[str], ...], dict[str, float]]:
    sections: list[DocSection] = []
    for path in sorted(root.rglob("*")):
        if path.suffix not in DOC_SUFFIXES or not path.is_file():
            continue
        relative_path = path.relative_to(root).as_posix()
        sections.extend(_split_sections(relative_path, path.read_text(encoding="utf-8", errors="replace")))

    term_counts = tuple(
        Counter(_tokens(section.text))
        + Counter({token: _TITLE_WEIGHT for token in _tokens(f"{section.title} {section.heading}")})
        for section in sections
    )
    document_frequency: Counter[str] = Counter()
    for counts in term_counts:
        document_frequency.update(counts.keys())
    total = max(len(sections), 1)
    idf = {term: math.log(1 + total / frequency) for term, frequency in document_frequency.items()}
    return tuple(sections), term_counts, idf


def _snippet(text: str, terms: set[str]) -> str:
    lowered = text.lower()
    positions = [index for term in terms if (index := lowered.find(term)) >= 0]
    start = max(min(positions) - SNIPPET_CHARS // 4, 0) if positions else 0
    snippet = text[start : start + SNIPPET_CHARS].strip()
    prefix = "..." if start > 0 else ""
    suffix = "..." if start + SNIPPET_CHARS < len(text) else ""
    return f"{prefix}{snippet}{suffix}"


def _resolve_terms(terms: set[str], idf: dict[str, float]) -> dict[str, tuple[str, float]]:
    """Map each query term to the indexed term that answers it and the weight that match earns.

    An exact match keeps full weight. A term with no exact match falls back to its closest indexed
    term (a typo such as "guardrials" for "guardrails") at ``_FUZZY_WEIGHT``. Terms with no close
    match are left out.
    """
    resolved: dict[str, tuple[str, float]] = {}
    for term in terms:
        if term in idf:
            resolved[term] = (term, 1.0)
            continue
        close = difflib.get_close_matches(term, idf, n=1, cutoff=_FUZZY_CUTOFF)
        if close:
            resolved[term] = (close[0], _FUZZY_WEIGHT)
    return resolved


def search(query: str, limit: int = DEFAULT_LIMIT, root: Path | None = None) -> list[dict[str, str | float]]:
    """Return the best-matching documentation sections for ``query``."""
    docs_root = root or docs_dir()
    terms = set(_tokens(query))
    if docs_root is None or not docs_root.is_dir() or not terms:
        return []
    sections, term_counts, idf = _load_index(docs_root.resolve())
    resolved = _resolve_terms(terms, idf)

    scored: list[tuple[float, int]] = []
    for index, counts in enumerate(term_counts):
        matched = [(indexed, weight) for indexed, weight in resolved.values() if indexed in counts]
        if not matched:
            continue
        length_norm = 1 + math.log(1 + sum(counts.values()))
        score = sum(weight * idf[indexed] * (1 + math.log(counts[indexed])) for indexed, weight in matched)
        score = score / length_norm * len(matched) / len(terms)
        scored.append((score, index))
    scored.sort(reverse=True)

    snippet_terms = {indexed for indexed, _ in resolved.values()}
    results: list[dict[str, str | float]] = []
    for score, index in scored[: max(1, min(limit, MAX_LIMIT))]:
        section = sections[index]
        results.append(
            {
                "path": section.path,
                "title": section.title,
                "section": section.heading,
                "score": round(score, 3),
                "excerpt": _snippet(section.text, snippet_terms),
            }
        )
    return results


def search_docs(query: str, limit: int = DEFAULT_LIMIT) -> str:
    """Return ``search`` results as the JSON payload of the ``search_docs`` tool."""
    if not query.strip():
        return json.dumps({"status": "error", "message": "query is required"})
    if docs_dir() is None:
        return json.dumps(
            {
                "status": "unavailable",
                "message": "NeMo Helix documentation was not found. The nemo-helix package bundles it; set NHX_DOCS_ROOT to a docs/ directory if this install omits it.",
            }
        )
    results = search(query, limit)
    if not results:
        return json.dumps({"status": "no_results", "message": f"No documentation matched {query!r}."})
    return json.dumps({"status": "ok", "results": results}, indent=2)
