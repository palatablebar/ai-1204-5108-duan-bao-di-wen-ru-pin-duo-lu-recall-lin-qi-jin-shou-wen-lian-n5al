"""Public data contracts for the dairy SKU BM25 retriever module."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Bm25Config:
    """BM25 Okapi hyperparameters and softmax normalization temperature."""

    k1: float = 1.5
    b: float = 0.75
    temperature: float = 1.0
    title_boost: float = 2.0
    spec_boost: float = 1.5

    def validate(self) -> None:
        if self.k1 < 0.0:
            raise ValueError(f"k1 must be non-negative, got {self.k1}")
        if not 0.0 <= self.b <= 1.0:
            raise ValueError(f"b must be within [0, 1], got {self.b}")
        if self.temperature <= 0.0:
            raise ValueError(f"temperature must be positive, got {self.temperature}")


@dataclass(frozen=True)
class DairySkuDocument:
    """Searchable chilled dairy SKU document combining title, protein, and spec attributes."""

    sku_id: str
    lot_id: str
    title: str
    category: str
    protein_g_per_100ml: float
    volume_ml: int
    flavors: tuple[str, ...] = ()
    cultures: tuple[str, ...] = ()
    extra_boost: float = 0.0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DairySkuDocument":
        return cls(
            sku_id=str(raw["sku_id"]),
            lot_id=str(raw.get("lot_id", raw["sku_id"])),
            title=str(raw.get("title", "")),
            category=str(raw.get("category", "pasteurized_milk")),
            protein_g_per_100ml=float(raw.get("protein_g_per_100ml", 0.0)),
            volume_ml=int(raw.get("volume_ml", 0)),
            flavors=tuple(str(v) for v in raw.get("flavors", ())),
            cultures=tuple(str(v) for v in raw.get("cultures", ())),
            extra_boost=float(raw.get("extra_boost", 0.0)),
        )

    def spec_tokens_text(self) -> str:
        protein_tag = f"{self.protein_g_per_100ml:.1f}g"
        volume_tag = f"{self.volume_ml}ml"
        high_protein = "高蛋白" if self.protein_g_per_100ml >= 3.6 else "常规蛋白"
        parts = [
            self.category,
            protein_tag,
            volume_tag,
            high_protein,
            *self.flavors,
            *self.cultures,
        ]
        return " ".join(parts)


@dataclass(frozen=True)
class Bm25RecallRequest:
    """Input query and candidate documents for M1 BM25 recall."""

    query: str
    documents: tuple[DairySkuDocument, ...]
    top_k: int = 10
    config: Bm25Config = field(default_factory=Bm25Config)


@dataclass(frozen=True)
class Bm25RecallCandidate:
    """Single BM25 recall candidate with raw score and log-sum-exp normalized weight."""

    sku_id: str
    lot_id: str
    rank: int
    raw_bm25_score: float
    normalized_prob: float
    matched_terms: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "lot_id": self.lot_id,
            "rank": self.rank,
            "raw_bm25_score": round(self.raw_bm25_score, 6),
            "normalized_prob": round(self.normalized_prob, 6),
            "matched_terms": list(self.matched_terms),
        }


@dataclass(frozen=True)
class Bm25RecallResult:
    """Output payload of M1 dairy SKU BM25 recall."""

    query_tokens: tuple[str, ...]
    candidates: tuple[Bm25RecallCandidate, ...]
    sanitized_non_finite_count: int
    max_raw_score: float
    min_raw_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_tokens": list(self.query_tokens),
            "candidates": [item.to_dict() for item in self.candidates],
            "sanitized_non_finite_count": self.sanitized_non_finite_count,
            "max_raw_score": round(self.max_raw_score, 6),
            "min_raw_score": round(self.min_raw_score, 6),
        }
