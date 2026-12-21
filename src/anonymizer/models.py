"""Shared data models."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class BlockKind(str, Enum):
    PARAGRAPH = "paragraph"
    HEADING = "heading"
    LIST_ITEM = "list_item"
    TABLE_CELL = "table_cell"


@dataclass
class TextBlock:
    text: str
    kind: BlockKind = BlockKind.PARAGRAPH
    level: int | None = None  # heading level 1–6
    page: int | None = None  # 1-based page index when known (PDF)


@dataclass
class ExtractedDoc:
    source_path: str
    blocks: list[TextBlock] = field(default_factory=list)
    used_ocr: bool = False
    page_count: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def full_text(self) -> str:
        """Join blocks with blank lines for language detection / flat analysis."""
        parts: list[str] = []
        for b in self.blocks:
            t = b.text.strip()
            if t:
                parts.append(t)
        return "\n\n".join(parts)


@dataclass
class EntityHit:
    entity_type: str
    text: str
    start: int
    end: int
    score: float
    source: str = ""  # e.g. spacy:fi, pattern, denylist
    pos: list[str] = field(default_factory=list)
    single_token: bool = False
    spacy_label: str = ""
    proposal: bool = False  # spaCy-only soft hit awaiting Review / corroboration


@dataclass
class LanguageDecision:
    mode: str  # auto | forced
    detected: list[str]  # en, fi (what detector saw)
    nlp_passes: list[str]  # en and/or fi to run
    reason: str = ""


@dataclass
class AnonymizeResult:
    anonymized_text: str
    entity_counts: dict[str, int]
    mapping: dict[str, str]  # placeholder -> original
    language: LanguageDecision
    hits: list[EntityHit] = field(default_factory=list)
    # Operating mode: extract | standard | strict
    mode: str = "strict"
    # placeholder | remove — how spans were replaced in the body
    redact_style: str = "placeholder"
    # spaCy soft proposals omitted from auto output (placeholder → surface)
    proposals: dict[str, str] = field(default_factory=dict)
    # placeholder → FP-log metadata for Review keep-clear instrumentation
    hit_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    # placeholder → other exact surfaces that share it (inflections, short
    # names, case variants). Native scrub and review match these literally.
    alias_surfaces: dict[str, list[str]] = field(default_factory=dict)
    # Spans the engine replaced, in repaired-block coordinates:
    # (block_index, start, end, placeholder, surface). Review accept-all
    # replays these so two types can share one surface (a city that is also
    # a location) and still match the engine block for block.
    redaction_spans: list[tuple[int, int, int, str, str]] = field(default_factory=list)
