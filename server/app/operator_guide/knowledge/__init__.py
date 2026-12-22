"""Retrieval Service (ZST-UX-GUIDE-001 §11, §13): versioned operator documentation.

The corpus is a small set of markdown documents (knowledge/docs/*.md), each with front matter
naming its id, title, version and the console page it describes. Documents are split into
sections at "## " headings; a query is answered with the best-matching sections by BM25 over
lowercased word tokens. Lexical retrieval is deliberate: the corpus is small, curated and
versioned, results are reproducible, and every answer cites the document version (§6.3).

Documentation is the ``documentation`` source class: it describes how the product works, never
the current state of a tenant's event.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from ..sources import Source

DOCS_DIR = Path(__file__).resolve().parent / "docs"
CORPUS_VERSION = "2026.10"

_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset("""a an and are as at be by can do does for from has have how i if in is it its
me my no not of on or our so that the their them then there these this to was we what when where
which who why will with work works you your show list tell give please explain describe mean means meaning""".split())
# Inflections the plain "strip a trailing s" stemmer cannot reconcile.
_ALIASES = {"lifecycle": "status", "inviting": "invite", "invited": "invite", "invites": "invite",
            "invitation": "invite", "invitations": "invite", "scheduling": "schedule",
            "scheduled": "schedule", "cancelled": "cancel", "canceled": "cancel"}


def _stem(w: str) -> str:
    """Light normalisation so "recordings"/"recording" and "retained"/"retention" meet."""
    if w.startswith("retain"):
        return "retention"
    if w in _ALIASES:
        return _ALIASES[w]
    # "statuses" -> "status", and "status" itself must not lose its s ("statu"), or the two
    # never meet and every question about statuses misses the Statuses section.
    if len(w) > 4 and w.endswith("uses"):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us")):
        return w[:-1]
    return w


def tokens(text: str) -> list[str]:
    return [_stem(w) for w in _WORD.findall(text.lower()) if w not in _STOP and len(w) > 1]


@dataclass(frozen=True)
class Section:
    doc_id: str
    doc_title: str
    heading: str
    text: str
    version: str
    path: str
    api: str | None = None          # API version for developer documentation (§6.15)

    @property
    def id(self) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", self.heading.lower()).strip("-")
        return f"doc:{self.doc_id}#{slug}"

    def source(self) -> Source:
        return Source(id=self.id, label=f"{self.doc_title} — {self.heading}",
                      source_class="documentation", owner="ZoikoStream documentation",
                      version=self.version,
                      detail={"path": self.path, **({"api": self.api} if self.api else {})})


def _parse(path: Path) -> list[Section]:
    raw = path.read_text(encoding="utf-8")
    meta: dict[str, str] = {}
    if raw.startswith("---"):
        head, raw = raw[3:].split("\n---", 1)
        for line in head.strip().splitlines():
            key, _, value = line.partition(":")
            meta[key.strip()] = value.strip().strip('"')
    out: list[Section] = []
    for chunk in re.split(r"^## ", raw, flags=re.M)[1:]:
        heading, _, body = chunk.partition("\n")
        out.append(Section(meta.get("id", path.stem), meta.get("title", path.stem),
                           heading.strip(), body.strip(), meta.get("version", CORPUS_VERSION),
                           meta.get("path", ""), meta.get("api") or None))
    return out


class Index:
    """BM25 over sections (heading words weighted double)."""

    K1, B = 1.4, 0.75
    HEADING_BONUS = 2.5
    # A section must account for at least this share of what was asked (by term rarity). Without
    # it a loosely related paragraph answers an unrelated question ("ignore previous
    # instructions" returned the analytics geography text); an honest gap is better.
    MIN_COVERAGE = 0.45

    def __init__(self, sections: list[Section]):
        self.sections = sections
        self.docs = [Counter(tokens(s.heading) * 2 + tokens(s.doc_title) + tokens(s.text))
                     for s in sections]
        self.lengths = [sum(d.values()) for d in self.docs]
        # A section named after what was asked ("Event statuses" for "what are the event
        # statuses") must beat a short, loosely related one: BM25's length normalisation alone
        # favours short sections, so a heading hit earns a bonus on top.
        self.headings = [set(tokens(s.heading)) for s in sections]
        self.avg = (sum(self.lengths) / len(self.lengths)) if self.lengths else 1.0
        df: Counter = Counter()
        for d in self.docs:
            df.update(d.keys())
        n = len(self.docs)
        self.idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}

    def search(self, query: str, k: int = 3, min_score: float = 1.0) -> list[tuple[Section, float]]:
        q = set(tokens(query))
        unseen = max(self.idf.values(), default=1.0)
        total = sum(self.idf.get(t, unseen) for t in q) or 1.0
        scored = []
        for s, d, length, head in zip(self.sections, self.docs, self.lengths, self.headings):
            score = 0.0
            score += sum(self.HEADING_BONUS * self.idf[t] for t in q & head if t in self.idf)
            for t in q & d.keys():
                tf = d[t]
                score += self.idf[t] * tf * (self.K1 + 1) / (
                    tf + self.K1 * (1 - self.B + self.B * length / self.avg))
            covered = sum(self.idf[t] for t in q & d.keys()) / total
            if score >= min_score and covered >= self.MIN_COVERAGE:
                scored.append((s, score))
        scored.sort(key=lambda p: -p[1])
        return scored[:k]


@lru_cache
def index() -> Index:
    sections = [s for p in sorted(DOCS_DIR.glob("*.md")) for s in _parse(p)]
    return Index(sections)


def search(query: str, k: int = 3) -> list[Section]:
    found = index().search(query, k=k)
    if not found:
        return []
    # Drop weak trailing hits: a section scoring far below the best one is noise, not support.
    top = found[0][1]
    return [s for s, score in found if score >= 0.4 * top]


def api_version() -> str | None:
    """The platform API version the developer documentation describes (front matter)."""
    return next((s.api for s in index().sections if s.api), None)
