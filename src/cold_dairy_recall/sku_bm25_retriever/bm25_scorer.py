"""BM25 tokenization, Okapi scoring, and shifted Log-Sum-Exp numerical stabilization."""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Iterable, Sequence

from cold_dairy_recall.sku_bm25_retriever.contracts import (
    Bm25Config,
    DairySkuDocument,
)

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]+(?:\.[a-z0-9]+)?")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def tokenize_dairy_text(text: str) -> list[str]:
    """Tokenize mixed Chinese dairy descriptors and numeric spec strings (e.g., 4.0g, 250ml)."""
    if not text:
        return []
    lowered = text.lower()
    tokens: list[str] = []
    tokens.extend(_ASCII_TOKEN_RE.findall(lowered))
    for run in _CJK_RUN_RE.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
            continue
        if len(run) <= 4:
            tokens.append(run)
        for idx in range(len(run) - 1):
            tokens.append(run[idx : idx + 2])
    return tokens


def log_sum_exp(values: Sequence[float]) -> float:
    """Compute log(sum(exp(x_i))) without overflow or underflow using max-shift trick."""
    if not values:
        return float("-inf")
    finite_vals = [v for v in values if math.isfinite(v)]
    if not finite_vals:
        return float("-inf")
    max_val = max(finite_vals)
    sum_exp = math.fsum(math.exp(v - max_val) for v in finite_vals)
    return max_val + math.log(sum_exp)


def normalize_scores_logsumexp(
    raw_scores: Sequence[float],
    temperature: float = 1.0,
) -> tuple[list[float], int]:
    """Convert arbitrary extreme scores into a valid probability simplex via shifted Log-Sum-Exp.

    Handles - Sanitizes NaN / +Inf / -Inf scores before softmax so no NaN leaks downstream.
    - Subtracts the maximum scaled score before exponentiation so +1000 does not raise
      OverflowError and -1000 does not underflow to 0/0.
    """
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ValueError(f"temperature must be finite and positive, got {temperature}")
    if not raw_scores:
        return [], 0

    sanitized_count = 0
    finite_indices: list[int] = []
    scaled_finite: list[float] = []
    for idx, score in enumerate(raw_scores):
        if not isinstance(score, (int, float)) or not math.isfinite(score):
            sanitized_count += 1
            continue
        finite_indices.append(idx)
        scaled_finite.append(float(score) / temperature)

    probs = [0.0] * len(raw_scores)
    if not finite_indices:
        return probs, sanitized_count

    max_scaled = max(scaled_finite)
    shifted_exps = [math.exp(val - max_scaled) for val in scaled_finite]
    denom = math.fsum(shifted_exps)
    if denom <= 0.0 or not math.isfinite(denom):
        uniform = 1.0 / len(finite_indices)
        for idx in finite_indices:
            probs[idx] = uniform
        return probs, sanitized_count

    for idx, weight in zip(finite_indices, shifted_exps):
        probs[idx] = weight / denom
    return probs, sanitized_count


class DairyBm25Index:
    """In-memory Okapi BM25 index tailored for convenience-store chilled dairy SKUs."""

    def __init__(self, documents: Sequence[DairySkuDocument], config: Bm25Config | None = None) -> None:
        self.config = config or Bm25Config()
        self.config.validate()
        self.documents = tuple(documents)
        self._doc_term_freqs: list[Counter[str]] = []
        self._doc_lengths: list[float] = []
        self._doc_freq: Counter[str] = Counter()
        self._avg_doc_len: float = 0.0
        self._build_index()

    def _build_index(self) -> None:
        total_len = 0.0
        for doc in self.documents:
            tf: Counter[str] = Counter()
            title_tokens = tokenize_dairy_text(doc.title)
            spec_tokens = tokenize_dairy_text(doc.spec_tokens_text())
            for tok in title_tokens:
                tf[tok] += self.config.title_boost
            for tok in spec_tokens:
                tf[tok] += self.config.spec_boost
            doc_len = float(sum(tf.values()))
            self._doc_term_freqs.append(tf)
            self._doc_lengths.append(doc_len)
            total_len += doc_len
            for unique_term in tf:
                self._doc_freq[unique_term] += 1
        self._avg_doc_len = (total_len / len(self.documents)) if self.documents else 0.0

    def idf(self, term: str) -> float:
        """Compute Robertson-Sparck Jones IDF with +1 smoothing to avoid negative IDF."""
        n_docs = len(self.documents)
        df = self._doc_freq.get(term, 0)
        if n_docs == 0 or df == 0:
            return 0.0
        return math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))

    def score_all(self, query_tokens: Iterable[str]) -> list[tuple[int, float, tuple[str, ...]]]:
        """Score every indexed dairy document against tokenized query terms."""
        unique_query_terms = list(dict.fromkeys(query_tokens))
        if not unique_query_terms or not self.documents:
            return []

        k1 = self.config.k1
        b = self.config.b
        avg_dl = max(self._avg_doc_len, 1e-9)
        scored: list[tuple[int, float, tuple[str, ...]]] = []

        for idx, doc in enumerate(self.documents):
            tf_map = self._doc_term_freqs[idx]
            dl = self._doc_lengths[idx]
            matched: list[str] = []
            bm25_sum = 0.0
            for term in unique_query_terms:
                tf = tf_map.get(term, 0.0)
                if tf <= 0.0:
                    continue
                matched.append(term)
                term_idf = self.idf(term)
                norm_tf = (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * (dl / avg_dl)))
                bm25_sum += term_idf * norm_tf
            if matched or (math.isfinite(doc.extra_boost) and doc.extra_boost != 0.0):
                raw_score = bm25_sum + doc.extra_boost
                scored.append((idx, raw_score, tuple(matched)))
        return scored
