"""Frozen path-only lexical control shared by offline and provider benchmarks."""

import hashlib
import math
import re
from collections import Counter
from typing import List


def corpus_path_digest(paths: List[str]) -> str:
    return hashlib.sha256("\n".join(paths).encode()).hexdigest()


_SPLIT = re.compile(r"[^A-Za-z0-9]+")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def tokenize(text: str) -> List[str]:
    """Lowercased tokens from a string, splitting on non-alphanumerics and
    camelCase boundaries. Used identically for corpus paths and queries."""
    out: List[str] = []
    for part in _SPLIT.split(text):
        if not part:
            continue
        for sub in _CAMEL.split(part):
            if sub:
                out.append(sub.lower())
    return out


class BM25PathRanker:
    """A deterministic BM25 ranker over corpus file paths + names.

    Documents are the frozen corpus paths; each document's "text" is the token
    set of its path (directory names, file stem, extension). This is a genuine
    lexical arm but weaker than full-text BM25 — it ranks on identifiers present
    in the path, not file bodies — and by construction sends no source text
    off-host (zero egress).
    """

    k1 = 1.5
    b = 0.75

    def __init__(self, doc_ids: List[str]):
        self.doc_ids = doc_ids
        self.doc_tokens = [tokenize(d) for d in doc_ids]
        self.doc_len = [len(t) for t in self.doc_tokens]
        self.avgdl = (sum(self.doc_len) / len(self.doc_len)) if self.doc_len else 0.0
        self.tf = [Counter(t) for t in self.doc_tokens]
        df: Counter = Counter()
        for toks in self.doc_tokens:
            for term in set(toks):
                df[term] += 1
        n = len(doc_ids)
        self.idf = {term: math.log(1 + (n - d + 0.5) / (d + 0.5)) for term, d in df.items()}

    def rank(self, query: str) -> List[str]:
        q_terms = tokenize(query)
        scores: List[tuple[float, int]] = []
        for i, (tf, dl) in enumerate(zip(self.tf, self.doc_len)):
            s = 0.0
            for term in q_terms:
                if term not in tf:
                    continue
                idf = self.idf.get(term, 0.0)
                freq = tf[term]
                denom = freq + self.k1 * (
                    1 - self.b + self.b * (dl / self.avgdl if self.avgdl else 0.0)
                )
                s += idf * (freq * (self.k1 + 1)) / denom
            if s > 0.0:
                scores.append((s, i))
        # Deterministic: score desc, then doc-id asc for ties.
        scores.sort(key=lambda x: (-x[0], self.doc_ids[x[1]]))
        return [self.doc_ids[i] for _, i in scores]
