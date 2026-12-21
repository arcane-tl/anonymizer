"""Post-anonymization review: accept, reject, and add redactions."""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from typing import Iterable, Literal

from rich.console import Console
from rich.table import Table

from anonymizer.anonymize.mapping import (
    TYPE_LABELS,
    normalize_entity_text,
    placeholder_label,
)
from anonymizer.anonymize.surfaces import (
    find_surface_spans,
    span_matches_surface_edges,
)

# Same status a process gets from SIGINT. Wrappers and GUIs must treat this
# as "the user cancelled", not as a failed anonymize.
USER_CANCEL_EXIT = 130


def batch_exit_code(*, ok: int, cancelled: int, failed: int) -> int:
    """Exit status for one run or a batch of files.

    A real failure is 1. A run where every file was cancelled (nothing
    written) is :data:`USER_CANCEL_EXIT`. Mixed success and cancel, with
    no failures, is 0 so callers can use the files that were written.
    """
    if failed > 0:
        return 1
    if cancelled > 0 and ok <= 0:
        return USER_CANCEL_EXIT
    return 0


def format_done_line(
    *, ok: int, cancelled: int, failed: int, mode: str = ""
) -> str:
    """``done:`` line when a run was cancelled or had failures.

    All-success keeps the historical ``done: N file(s) ok`` wording at the
    call site. Zero counts are left off so a pure cancel does not say
    "0 failed".
    """
    parts = [f"{ok} ok"]
    if cancelled > 0:
        parts.append(f"{cancelled} cancelled")
    if failed > 0:
        parts.append(f"{failed} failed")
    suffix = f" (mode={mode})" if mode else ""
    return "done: " + ", ".join(parts) + suffix

# [ORG_1], ORG_1, org_1, [PLATE_FI_2], VIN_1, FI_HETU_1, etc.
_PLACEHOLDER_RE = re.compile(
    r"^\[?"
    r"([A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)*)"
    r"_(\d+)"
    r"\]?$"
)

# Reverse of common TYPE_LABELS for review type chips / add-redact.
_LABEL_TO_ENTITY: dict[str, str] = {}
for _ent, _lab in TYPE_LABELS.items():
    _LABEL_TO_ENTITY.setdefault(_lab, _ent)

# Types offered in the UI "Redact as…" menu (entity_type values).
REVIEW_ADD_TYPES: list[tuple[str, str]] = [
    ("PERSON", "Person"),
    ("ORG", "Organization"),
    ("EMAIL_ADDRESS", "Email"),
    ("PHONE_NUMBER", "Phone"),
    ("STREET", "Street"),
    ("CITY", "City"),
    ("LOCATION", "Location"),
    ("FI_HETU", "Finnish personal ID"),
    ("FI_BUSINESS_ID", "Business ID"),
    ("IBAN_CODE", "IBAN"),
    ("URL", "URL"),
    ("CUSTOM", "Custom / other"),
]

FindingSource = Literal["auto", "user"]


def normalize_placeholder(token: str) -> str | None:
    """Normalize user token to canonical ``[TYPE_n]`` form, or None if invalid."""
    t = token.strip()
    if not t:
        return None
    m = _PLACEHOLDER_RE.match(t)
    if not m:
        return None
    label = m.group(1).upper()
    n = m.group(2)
    return f"[{label}_{n}]"


def placeholder_type_label(placeholder: str) -> str:
    """Return type label from ``[ORG_1]`` → ``ORG``."""
    body = placeholder.strip().strip("[]")
    parts = body.rsplit("_", 1)
    if len(parts) == 2 and parts[1].isdigit():
        return parts[0].upper()
    return body.upper()


def entity_type_from_placeholder(placeholder: str) -> str:
    """Map placeholder label toward an engine entity type (best effort)."""
    label = placeholder_type_label(placeholder)
    return _LABEL_TO_ENTITY.get(label, label)


def count_surface_occurrences(blocks: list[str], surface: str) -> int:
    """Count non-overlapping occurrences of ``surface`` in blocks.

    Word-like surfaces must sit on a token boundary, same rule as redaction,
    so ``Matti`` does not count inside ``Mattila``.
    """
    if not surface:
        return 0
    return sum(len(find_surface_spans(block, surface)) for block in blocks)


def linked_surfaces(original: str, aliases: Iterable[str] | None = None) -> list[str]:
    """Canonical cleartext plus linked aliases, exact strings, no duplicates."""
    seen: set[str] = set()
    out: list[str] = []
    for raw in (original, *(aliases or ())):
        clear = (raw or "").strip()
        if not clear or clear in seen:
            continue
        seen.add(clear)
        out.append(clear)
    return out


def _search_forms(surface: str) -> list[str]:
    """Exact surface plus NBSP/space twins. Longer callers still sort these."""
    forms: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        if value and value not in seen:
            seen.add(value)
            forms.append(value)

    add(surface)
    if "\u00a0" in surface:
        add(surface.replace("\u00a0", " "))
    if " " in surface:
        add(surface.replace(" ", "\u00a0"))
    return forms


def _plan_redaction_spans(
    text: str,
    groups: Iterable[tuple[str, Iterable[str]]],
) -> list[tuple[int, int, str]]:
    """Non-overlapping ``(start, end, placeholder)`` spans in document order.

    Longer surfaces are claimed first so ``Sami Lindholmille`` wins over
    ``Sami Lindholm`` and a short alias cannot eat the inside of a longer
    word (``Matti`` / ``Mattila``, ``Matin`` / ``Matinkylässä``).
    """
    if not text:
        return []
    jobs: list[tuple[int, str, str]] = []
    for placeholder, surfaces in groups:
        seen: set[str] = set()
        for surface in surfaces:
            for form in _search_forms((surface or "").strip()):
                if form in seen:
                    continue
                seen.add(form)
                jobs.append((-len(form), placeholder, form))
    if not jobs:
        return []
    jobs.sort()
    occupied = bytearray(len(text))
    found: list[tuple[int, int, str]] = []
    for _neg_len, placeholder, form in jobs:
        for start, end in find_surface_spans(text, form):
            if start < 0 or end > len(text) or start >= end:
                continue
            if any(occupied[start:end]):
                continue
            occupied[start:end] = b"\x01" * (end - start)
            found.append((start, end, placeholder))
    found.sort(key=lambda item: item[0])
    return found


def review_highlight_spans(
    text: str,
    findings: Iterable[ReviewFinding],
    *,
    placeholders: Iterable[str] | None = None,
) -> dict[str, list[tuple[int, int]]]:
    """Spans the review window paints for each finding.

    Includes the canonical surface and every linked alias. Overlaps are
    resolved longest-first with token-boundary protection.
    """
    allowed = None if placeholders is None else set(placeholders)
    groups: list[tuple[str, list[str]]] = []
    for finding in findings:
        if allowed is not None and finding.placeholder not in allowed:
            continue
        surfaces = linked_surfaces(finding.original, finding.aliases)
        if surfaces:
            groups.append((finding.placeholder, surfaces))
    grouped: dict[str, list[tuple[int, int]]] = {}
    for start, end, placeholder in _plan_redaction_spans(text, groups):
        grouped.setdefault(placeholder, []).append((start, end))
    return grouped


def _count_linked(blocks: Iterable[str], surfaces: Iterable[str]) -> int:
    group = ("_", list(surfaces))
    return sum(len(_plan_redaction_spans(block, [group])) for block in blocks)


def _clean_aliases(original: str, raw: Iterable[str] | None) -> list[str]:
    """Drop blanks and the canonical surface itself; keep distinct casings."""
    seen = {(original or "").strip()}
    out: list[str] = []
    for item in raw or []:
        alias = (item or "").strip()
        if not alias or alias in seen:
            continue
        seen.add(alias)
        out.append(alias)
    return out


def collapse_ws(text: str) -> str:
    """Strip ends and collapse internal whitespace to single spaces."""
    return " ".join(text.split())


def resolve_surface_in_blocks(blocks: list[str], text: str) -> str | None:
    """Return an exact substring of ``blocks`` suitable for redaction, or None.

    Tries stripped selection, then whitespace-collapsed form if that exact
    string appears in the document (so UI selection and apply() stay in sync).
    """
    if not text or not blocks:
        return None
    candidates: list[str] = []
    stripped = text.strip()
    if stripped:
        candidates.append(stripped)
    collapsed = collapse_ws(text)
    if collapsed and collapsed not in candidates:
        candidates.append(collapsed)
    # Prefer longer exact matches when both work
    for surface in sorted(candidates, key=len, reverse=True):
        if count_surface_occurrences(blocks, surface) > 0:
            return surface
    return None


# Private-use shields. A rejected surface can share a token with a finding
# that is still on; the later sweep would otherwise clip it. The marker
# moves when the document already contains this shape, and the index is
# private-use text so a bare digit or capital token cannot rewrite it.
_SHIELD_OPEN = "\uE000"
_SHIELD_CLOSE = "\uE002"
_SHIELD_INDEX_BASE = 0xE010
_SHIELD_INDEX_RADIX = 16


def _span_overlaps(
    start: int, end: int, spans: list[tuple[int, int, str]]
) -> bool:
    return any(start < right and left < end for left, right, _ph in spans)


def _flexible_spans(text: str, surfaces: Iterable[str]) -> list[tuple[int, int]]:
    """Spans a multi-token surface covers when the gap is flexible.

    Same gap as ``apply_known_surfaces``: spaces, NBSP, or one or two
    newlines between tokens (``Sami\\nLindholm``, ``MAIJA\\nVIRTANEN``).
    """
    from anonymizer.anonymize.engine import _flexible_token_pattern

    found: list[tuple[int, int]] = []
    seen: set[str] = set()
    for raw in surfaces:
        surface = (raw or "").strip()
        if not surface or surface in seen:
            continue
        seen.add(surface)
        pattern = _flexible_token_pattern(surface)
        if pattern is None:
            continue
        found.extend(
            (match.start(), match.end())
            for match in pattern.finditer(text)
            if span_matches_surface_edges(
                text, match.start(), match.end(), surface
            )
        )
    return found


def _keep_shield_spans(
    text_len: int,
    spans: list[tuple[int, int]],
    active: list[tuple[int, int, str]],
) -> list[tuple[int, int]]:
    """Longest spans that do not touch an active hit or each other."""
    claim = sorted(spans, key=lambda item: (-(item[1] - item[0]), item[0]))
    occupied = bytearray(text_len)
    kept: list[tuple[int, int]] = []
    for start, end in claim:
        if start < 0 or end > text_len or start >= end:
            continue
        if _span_overlaps(start, end, active):
            continue
        if any(occupied[start:end]):
            continue
        occupied[start:end] = b"\x01" * (end - start)
        kept.append((start, end))
    kept.sort()
    return kept


def _encode_shield_index(index: int) -> str:
    """Index as private-use digits U+E010..U+E01F. No ASCII letters or digits."""
    if index < 0:
        raise ValueError(index)
    chars: list[str] = []
    value = index
    while True:
        chars.append(chr(_SHIELD_INDEX_BASE + (value % _SHIELD_INDEX_RADIX)))
        value //= _SHIELD_INDEX_RADIX
        if value == 0:
            break
    chars.reverse()
    return "".join(chars)


def _decode_shield_index(payload: str) -> int:
    value = 0
    for ch in payload:
        value = value * _SHIELD_INDEX_RADIX + (ord(ch) - _SHIELD_INDEX_BASE)
    return value


def _marker_collides(text: str, marker: str) -> bool:
    """True when ``text`` already holds an ``open + marker ... close`` sentinel."""
    prefix = _SHIELD_OPEN + marker
    if prefix not in text or _SHIELD_CLOSE not in text:
        return False
    return (
        re.search(re.escape(prefix) + r"[^\uE002]*\uE002", text) is not None
    )


def _choose_shield_marker(text: str) -> str:
    """Marker whose shield shape is not already present in ``text``.

    Prefer U+E001. A literal ``\\uE000\\uE001...\\uE002`` (for example
    ``\\uE000\\uE0010\\uE002``) forces a different marker so restore leaves
    that text alone.
    """
    for code in range(0xE001, 0xE010):
        if code == 0xE002:
            continue
        marker = chr(code)
        if not _marker_collides(text, marker):
            return marker
    # Longer than every U+E003 already in the document, so the prefix cannot match.
    return "\uE003" * (text.count("\uE003") + 2)


def _shield_token(marker: str, index: int) -> str:
    return _SHIELD_OPEN + marker + _encode_shield_index(index) + _SHIELD_CLOSE


def _shield_rejected_surfaces(
    text: str,
    mapping: dict[str, str],
    extra: dict[str, list[str]] | None,
    protect: list[str],
) -> tuple[str, list[str], str]:
    """Replace rejected cleartext with sentinels that the sweep will not eat.

    Enabled multi-token surfaces count as active even when a newline sits
    between the tokens, so a shorter rejected token cannot split
    ``Sami\\nLindholm``. Rejected multi-token surfaces are shielded across
    that same gap. Spans that already belong to an active surface are left
    alone so a longer enabled name still wins over a shorter rejected alias.
    """
    if not text or not protect:
        return text, [], ""
    groups = [
        (ph, [original, *((extra or {}).get(ph) or [])])
        for ph, original in mapping.items()
    ]
    active = _plan_redaction_spans(text, groups) if mapping else []
    for placeholder, surfaces in groups:
        for start, end in _flexible_spans(text, surfaces):
            active.append((start, end, placeholder))
    protected = [
        (start, end)
        for start, end, _ph in _plan_redaction_spans(text, [("__protect__", protect)])
    ]
    protected.extend(_flexible_spans(text, protect))
    kept = _keep_shield_spans(len(text), protected, active)
    if not kept:
        return text, [], ""
    marker = _choose_shield_marker(text)
    pieces: list[str] = []
    saved: list[str] = []
    cursor = 0
    for start, end in kept:
        pieces.append(text[cursor:start])
        saved.append(text[start:end])
        pieces.append(_shield_token(marker, len(saved) - 1))
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces), saved, marker


def _restore_shields(text: str, saved: list[str], marker: str = "") -> str:
    if not saved or not text or not marker:
        return text
    pattern = re.compile(
        re.escape(_SHIELD_OPEN + marker)
        + r"([\uE010-\uE01F]+)"
        + re.escape(_SHIELD_CLOSE)
    )

    def repl(match: re.Match[str]) -> str:
        idx = _decode_shield_index(match.group(1))
        if 0 <= idx < len(saved):
            return saved[idx]
        return match.group(0)

    return pattern.sub(repl, text)


def _entity_map_for_active(
    mapping: dict[str, str],
    extra: dict[str, list[str]] | None,
):
    """EntityMap of enabled findings, keeping the review placeholder ids."""
    from anonymizer.anonymize.mapping import EntityMap

    entity_map = EntityMap()
    reverse: dict[str, str] = {}
    clears: dict[str, list[str]] = {}
    for placeholder, original in mapping.items():
        canonical = original or ""
        if not canonical.strip():
            continue
        reverse[placeholder] = canonical
        for alias in (extra or {}).get(placeholder) or []:
            cleaned = (alias or "").strip()
            if not cleaned or cleaned == canonical:
                continue
            bucket = clears.setdefault(placeholder, [])
            if cleaned not in bucket:
                bucket.append(cleaned)
    entity_map.reverse = reverse
    entity_map.extra_clears = clears
    return entity_map


def apply_mapping_to_text(
    text: str,
    mapping: dict[str, str],
    *,
    style: str = "placeholder",
    extra: dict[str, list[str]] | None = None,
) -> str:
    """Replace original surfaces with placeholders (or delete) in ``text``.

    Longer surfaces first so multi-token names win over substrings.
    ``extra`` lists linked aliases (inflections, first names, org short
    forms) that share a placeholder. Word-like surfaces stay on a token
    boundary. Placeholders absent from ``mapping`` are skipped.

    Also runs the normal-run sweep for newline-wrapped multi-token
    surfaces, orphan ALL-CAPS surname lines, and leftover ALL-CAPS
    tokens of a mapped person name. Only entries in ``mapping`` are
    redacted.
    """
    if not mapping or not text:
        return text
    from anonymizer.anonymize.engine import apply_known_surfaces

    entity_map = _entity_map_for_active(mapping, extra)
    if not entity_map.reverse:
        return text
    # Only the exact string "remove" deletes. Anything else stays a tag,
    # matching the previous review apply behaviour.
    engine_style = "remove" if style == "remove" else "placeholder"
    return apply_known_surfaces(text, entity_map, style=engine_style)


def apply_mapping_to_blocks(
    blocks: list[str],
    mapping: dict[str, str],
    *,
    style: str = "placeholder",
    extra: dict[str, list[str]] | None = None,
) -> list[str]:
    """Apply :func:`apply_mapping_to_text` to each block."""
    return [
        apply_mapping_to_text(b, mapping, style=style, extra=extra) for b in blocks
    ]


@dataclass
class ReviewFinding:
    """One unique surface under review (auto or user-added)."""

    placeholder: str
    original: str
    entity_type: str
    enabled: bool = True  # True = will redact
    source: FindingSource = "auto"
    occurrence_count: int = 1
    # Detector tags (spacy:fi, pattern:…); shown only when debug provenance is on
    detector_sources: list[str] = field(default_factory=list)
    # Other cleartext that shares this placeholder (inflections, short names,
    # org stems). The canonical string stays in ``original``.
    aliases: list[str] = field(default_factory=list)

    @property
    def type_label(self) -> str:
        return placeholder_type_label(self.placeholder)


@dataclass
class ReviewSession:
    """In-memory review: toggle tool suggestions and add missed redactions.

    Apply from **original** blocks + active mapping (not only un-redact of
    already anonymized text) so adds and rejects compose cleanly.
    """

    original_blocks: list[str]
    findings: list[ReviewFinding] = field(default_factory=list)
    # Engine replacements in repaired-block coordinates:
    # (block_index, start, end, placeholder, surface).
    redaction_spans: list[tuple[int, int, int, str, str]] = field(default_factory=list)
    # placeholder -> finding for O(1) lookup
    _by_ph: dict[str, ReviewFinding] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self._by_ph = {f.placeholder: f for f in self.findings}

    @classmethod
    def from_mapping(
        cls,
        original_blocks: list[str],
        mapping: dict[str, str],
        *,
        pre_keep_clear: Iterable[str] | None = None,
        hit_meta: dict[str, dict] | None = None,
        show_sources: bool = False,
        alias_surfaces: dict[str, list[str]] | None = None,
        redaction_spans: list[tuple[int, int, int, str, str]] | None = None,
    ) -> ReviewSession:
        """Build session from engine mapping (placeholder → original surface).

        ``alias_surfaces`` is optional and maps a placeholder to the other
        cleartext strings that share it (person inflections, first-name-only
        forms, case variants, ``bind_equivalent`` / org-stem short forms).
        Callers that only have the 1-to-1 map keep the old one-surface behaviour.

        ``redaction_spans`` is the engine's own replacements. Spans for
        findings the user kept are replayed, so a surface that belongs to
        two placeholders (a city that is also tagged as a location) stays
        on the tag the engine wrote. A span is left to the surface sweep
        when its finding was rejected, when it overlaps a rejected surface,
        or when a longer enabled surface covers it.
        """
        from anonymizer.anonymize.debug_log import sources_for_placeholder

        keep = {k for k in (pre_keep_clear or []) if k in mapping}
        alias_map = alias_surfaces or {}
        findings: list[ReviewFinding] = []
        blocks = list(original_blocks)
        for ph in sort_placeholders(mapping.keys()):
            original = mapping[ph]
            aliases = _clean_aliases(original, alias_map.get(ph))
            dets = (
                sources_for_placeholder(ph, hit_meta, surface=original)
                if show_sources
                else []
            )
            findings.append(
                ReviewFinding(
                    placeholder=ph,
                    original=original,
                    entity_type=entity_type_from_placeholder(ph),
                    enabled=ph not in keep,
                    source="auto",
                    occurrence_count=_count_linked(
                        blocks, linked_surfaces(original, aliases)
                    ),
                    detector_sources=list(dets),
                    aliases=aliases,
                )
            )
        return cls(
            original_blocks=blocks,
            findings=findings,
            redaction_spans=[tuple(span) for span in (redaction_spans or [])],
        )

    def get(self, placeholder: str) -> ReviewFinding | None:
        return self._by_ph.get(placeholder)

    def set_enabled(self, placeholder: str, enabled: bool) -> bool:
        f = self._by_ph.get(placeholder)
        if not f:
            return False
        f.enabled = enabled
        return True

    def toggle(self, placeholder: str) -> bool | None:
        """Flip enabled; return new state or None if missing."""
        f = self._by_ph.get(placeholder)
        if not f:
            return None
        f.enabled = not f.enabled
        return f.enabled

    def keep_clear_placeholders(self) -> list[str]:
        """Placeholders the user turned off (will appear in clear text)."""
        return [f.placeholder for f in self.findings if not f.enabled]

    def active_mapping(self) -> dict[str, str]:
        """Placeholder → original for findings still enabled (to redact)."""
        return {f.placeholder: f.original for f in self.findings if f.enabled}

    def active_alias_surfaces(self) -> dict[str, list[str]]:
        """Linked surfaces for findings still enabled.

        Same shape as ``EntityMap.extra_clears`` / ``AnonymizeResult.alias_surfaces``.
        Toggled-off findings are omitted so native PDF/DOCX scrub skips them.
        """
        out: dict[str, list[str]] = {}
        for finding in self.findings:
            if not finding.enabled or not finding.aliases:
                continue
            out[finding.placeholder] = list(finding.aliases)
        return out

    def summary_counts(self) -> dict[str, int]:
        on = sum(1 for f in self.findings if f.enabled)
        off = sum(1 for f in self.findings if not f.enabled)
        added = sum(1 for f in self.findings if f.source == "user")
        return {"redact": on, "keep_clear": off, "user_added": added, "total": len(self.findings)}

    def _used_placeholders(self) -> set[str]:
        return set(self._by_ph.keys())

    def _next_placeholder(self, entity_type: str) -> str:
        label = placeholder_label(entity_type)
        used = self._used_placeholders()
        # Also respect numbers already taken even if disabled
        n = 1
        while f"[{label}_{n}]" in used:
            n += 1
        return f"[{label}_{n}]"

    def add_redaction(self, text: str, entity_type: str) -> ReviewFinding:
        """Redact ``text`` (all same surfaces) as ``entity_type``.

        ``text`` must resolve to an exact substring of the original blocks
        (see :func:`resolve_surface_in_blocks`). If an existing finding already
        covers the same normalized surface and type label, re-enable it.
        """
        surface = resolve_surface_in_blocks(self.original_blocks, text)
        if not surface:
            raise ValueError(
                "Could not find that exact text in the document. "
                "Select a continuous phrase that appears in the body."
            )
        ent = entity_type.strip().upper() or "CUSTOM"
        label = placeholder_label(ent)
        norm = normalize_entity_text(surface)

        for f in self.findings:
            if placeholder_type_label(f.placeholder) != label:
                continue
            known = linked_surfaces(f.original, f.aliases)
            if not any(normalize_entity_text(item) == norm for item in known):
                continue
            f.enabled = True
            # find_surface_spans is case-sensitive. A selected casing that
            # is not already an exact linked surface stays visible unless
            # we store it. Promoting a new canonical string keeps the
            # previous exact text. An alias of a different surface does
            # not replace the canonical string.
            promote = (
                normalize_entity_text(f.original) == norm
                and len(surface) >= len(f.original)
                and surface != f.original
            )
            if surface not in known:
                f.aliases = _clean_aliases(f.original, [*f.aliases, surface])
            if promote:
                prior = f.original
                f.original = surface
                f.aliases = _clean_aliases(surface, [*f.aliases, prior])
            f.occurrence_count = _count_linked(
                self.original_blocks, linked_surfaces(f.original, f.aliases)
            )
            return f

        ph = self._next_placeholder(ent)
        finding = ReviewFinding(
            placeholder=ph,
            original=surface,
            entity_type=ent,
            enabled=True,
            source="user",
            occurrence_count=count_surface_occurrences(self.original_blocks, surface),
        )
        self.findings.append(finding)
        self._by_ph[ph] = finding
        # Keep list sorted by type then number for stable UI
        self.findings = [
            self._by_ph[k] for k in sort_placeholders(self._by_ph.keys())
        ]
        return finding

    def apply(
        self, *, style: str = "placeholder"
    ) -> tuple[list[str], dict[str, str]]:
        """Apply active redactions to original blocks.

        Returns ``(anonymized_blocks, active_mapping)``. Disabled findings
        stay in clear text, including when an enabled name shares a token
        with them or either name is split across a line.
        """
        mapping = self.active_mapping()
        extra = self.active_alias_surfaces()
        protect: list[str] = []
        for finding in self.findings:
            if finding.enabled:
                continue
            protect.extend(linked_surfaces(finding.original, finding.aliases))
        enabled = set(mapping)
        # Replay spans of findings the user kept. A longer enabled surface
        # (exact, or wrapped across a newline) wins over the shorter engine
        # span, and a span that sits on a rejected surface is not painted.
        # Turning one finding off does not drop the other spans.
        kept_spans = [span for span in self.redaction_spans if span[3] in enabled]
        source = self.original_blocks
        spans_by_block: dict[int, list[tuple[int, int, str, str]]] = {}
        if kept_spans:
            from anonymizer.extract.text_repair import repair_text_artifacts

            source = [repair_text_artifacts(block) for block in source]
            for block_index, start, end, placeholder, surface in kept_spans:
                spans_by_block.setdefault(block_index, []).append(
                    (start, end, placeholder, surface)
                )
        enabled_surfaces = _enabled_cleartext(mapping, extra)
        blocks: list[str] = []
        for index, block in enumerate(source):
            text = block
            pending = spans_by_block.get(index)
            if pending:
                text = _apply_redaction_spans(
                    text,
                    _select_replay_spans(
                        text,
                        pending,
                        enabled_surfaces=enabled_surfaces,
                        protect=protect,
                    ),
                    style=style,
                )
            shielded, saved, marker = _shield_rejected_surfaces(
                text, mapping, extra, protect
            )
            redacted = apply_mapping_to_text(
                shielded, mapping, style=style, extra=extra
            )
            blocks.append(_restore_shields(redacted, saved, marker))
        return blocks, dict(mapping)


def _enabled_cleartext(
    mapping: dict[str, str],
    extra: dict[str, list[str]] | None,
) -> list[str]:
    """Canonical strings and aliases for findings that are still on."""
    surfaces: list[str] = []
    for placeholder, original in mapping.items():
        surfaces.append(original)
        surfaces.extend((extra or {}).get(placeholder) or [])
    return surfaces


def _collect_surface_spans(text: str, surfaces: Iterable[str]) -> list[tuple[int, int]]:
    """Every exact and flexible-newline hit, overlaps included.

    A non-overlapping plan would drop a longer surface that loses a tie to
    a neighbor and still covers the engine span.
    """
    found: list[tuple[int, int]] = []
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in surfaces:
        for form in _search_forms((raw or "").strip()):
            if not form or form in seen:
                continue
            seen.add(form)
            cleaned.append(form)
            found.extend(find_surface_spans(text, form))
    found.extend(_flexible_spans(text, cleaned))
    return found


def _span_overlaps_region(start: int, end: int, left: int, right: int) -> bool:
    return start < right and left < end


def _select_replay_spans(
    text: str,
    spans: list[tuple[int, int, str, str]],
    *,
    enabled_surfaces: list[str],
    protect: list[str],
) -> list[tuple[int, int, str, str]]:
    """Engine spans that win longest-first on *text*.

    ``spans`` are already limited to findings the user kept. A shorter span
    under a longer enabled surface (the exact string, or the same tokens
    with a newline between them) is left for the sweep, so ``Matti Virtanen``
    is not clipped to ``Matti [PERSON_1]``. The engine placeholder stays
    when nothing longer covers it, including a same-length tie. A span that
    overlaps a rejected surface is left for the shielded sweep too.
    """
    if not text or not spans:
        return []
    longer = _collect_surface_spans(text, enabled_surfaces)
    rejected = _collect_surface_spans(text, protect) if protect else []
    chosen: list[tuple[int, int, str, str]] = []
    for start, end, placeholder, surface in spans:
        if start < 0 or end > len(text) or start >= end:
            continue
        width = end - start
        if any(
            _span_overlaps_region(start, end, left, right) and (right - left) > width
            for left, right in longer
        ):
            continue
        if any(
            _span_overlaps_region(start, end, left, right) for left, right in rejected
        ):
            continue
        chosen.append((start, end, placeholder, surface))
    return chosen


def _apply_redaction_spans(
    text: str,
    spans: list[tuple[int, int, str, str]],
    *,
    style: str,
) -> str:
    """Replace engine spans whose surface still sits at the recorded offsets.

    ``spans`` are ``(start, end, placeholder, surface)`` in *text*. A span
    that does not match its surface is left for the cleartext sweep.
    """
    if not text or not spans:
        return text
    chosen: list[tuple[int, int, str]] = []
    occupied: list[tuple[int, int]] = []
    ordered = sorted(spans, key=lambda item: (item[0], -(item[1] - item[0])))
    for start, end, placeholder, surface in ordered:
        if start < 0 or end > len(text) or start >= end or not surface:
            continue
        if text[start:end] != surface:
            continue
        if any(start < right and left < end for left, right in occupied):
            continue
        occupied.append((start, end))
        chosen.append((start, end, placeholder))
    if not chosen:
        return text
    chars = list(text)
    for start, end, placeholder in sorted(chosen, key=lambda item: item[0], reverse=True):
        replacement = "" if style == "remove" else placeholder
        chars[start:end] = list(replacement)
    return "".join(chars)


def parse_reject_list(
    user_input: str, valid: set[str]
) -> tuple[list[str], list[str]]:
    """Parse space/comma-separated tokens into (valid_keys, unknown_tokens)."""
    if not user_input or not user_input.strip():
        return [], []
    # Split on commas and whitespace
    raw_parts = re.split(r"[\s,;]+", user_input.strip())
    accepted: list[str] = []
    unknown: list[str] = []
    seen: set[str] = set()
    for part in raw_parts:
        if not part:
            continue
        # Accept-all / quit handled by caller for interactive
        key = normalize_placeholder(part)
        if key is None:
            unknown.append(part)
            continue
        if key not in valid:
            unknown.append(part)
            continue
        if key not in seen:
            seen.add(key)
            accepted.append(key)
    return accepted, unknown


def sort_placeholders(keys: Iterable[str]) -> list[str]:
    """Sort [TYPE_n] by type label then number."""

    def key_fn(ph: str) -> tuple[str, int]:
        body = ph.strip("[]")
        parts = body.rsplit("_", 1)
        if len(parts) == 2 and parts[1].isdigit():
            return parts[0], int(parts[1])
        return body, 0

    return sorted(keys, key=key_fn)


def format_review_table(mapping: dict[str, str], *, max_len: int = 80) -> Table:
    """Build a Rich table of placeholder → original (truncated for display)."""
    table = Table(show_header=True, header_style="bold", box=None, padding=(0, 2))
    table.add_column("Tag", style="cyan")
    table.add_column("Original text")
    for ph in sort_placeholders(mapping.keys()):
        original = mapping[ph]
        display = original.replace("\n", "↵ ")
        if len(display) > max_len:
            display = display[: max_len - 1] + "…"
        table.add_row(ph, display)
    return table


def unredact(
    text: str,
    mapping: dict[str, str],
    keep_clear: Iterable[str],
) -> str:
    """Replace selected placeholders with originals (longest first)."""
    keys = [k for k in keep_clear if k in mapping]
    # Longest placeholder first to avoid partial issues (unlikely but safe)
    keys.sort(key=len, reverse=True)
    out = text
    for ph in keys:
        out = out.replace(ph, mapping[ph])
    return out


def apply_review_to_blocks(
    blocks: list[str],
    mapping: dict[str, str],
    keep_clear: Iterable[str],
) -> tuple[list[str], dict[str, str]]:
    """Restore keep_clear placeholders in each block; return new map without them."""
    keep_set = {k for k in keep_clear if k in mapping}
    if not keep_set:
        return list(blocks), dict(mapping)
    new_blocks = [unredact(b, mapping, keep_set) for b in blocks]
    new_map = {k: v for k, v in mapping.items() if k not in keep_set}
    return new_blocks, new_map


def strip_placeholders(text: str, mapping: dict[str, str]) -> str:
    """Remove remaining placeholder tags from text (delete-style final render).

    Map keys are left unchanged for --map; only the body is stripped.
    Longest tags first; collapse horizontal whitespace left by deletions.
    """
    if not mapping or not text:
        return text
    keys = sorted(mapping.keys(), key=len, reverse=True)
    out = text
    for ph in keys:
        out = out.replace(ph, "")
    # Collapse spaces/tabs only (keep newlines)
    out = re.sub(r"[^\S\n]{2,}", " ", out)
    return out


def strip_placeholders_in_blocks(
    blocks: list[str], mapping: dict[str, str]
) -> list[str]:
    """Apply :func:`strip_placeholders` to each block."""
    if not mapping:
        return list(blocks)
    return [strip_placeholders(b, mapping) for b in blocks]


def recount_entities(mapping: dict[str, str]) -> dict[str, int]:
    """Approximate entity_counts from remaining placeholders."""
    counts: dict[str, int] = {}
    for ph in mapping:
        body = ph.strip("[]")
        parts = body.rsplit("_", 1)
        label = parts[0] if len(parts) == 2 and parts[1].isdigit() else body
        # Map display labels back toward engine types where obvious
        type_key = {
            "EMAIL": "EMAIL_ADDRESS",
            "PHONE": "PHONE_NUMBER",
            "IBAN": "IBAN_CODE",
            "IP": "IP_ADDRESS",
            "POSTAL": "FI_POSTAL_CODE",
            "PLATE_FI": "FI_LICENSE_PLATE",
            "PLATE": "LICENSE_PLATE",
            "VAT_FI": "FI_VAT",
            "VIN": "VEHICLE_VIN",
        }.get(label, label)
        counts[type_key] = counts.get(type_key, 0) + 1
    return counts


def _truncate_display(text: str, max_len: int = 70) -> str:
    display = text.replace("\n", "↵ ").replace("\r", "")
    if len(display) > max_len:
        return display[: max_len - 1] + "…"
    return display


def print_keep_clear_summary(
    mapping: dict[str, str],
    selected: Iterable[str],
    *,
    console: Console | None = None,
    max_len: int = 100,
) -> None:
    """Print tag + original for each item kept in clear text (confirmation)."""
    console = console or Console(stderr=True)
    keys = [k for k in sort_placeholders(selected) if k in mapping]
    if not keys:
        console.print("[dim]No items checked — keeping all redactions.[/dim]")
        return

    console.print(
        f"\n[bold]Keeping {len(keys)} item(s) in clear text[/bold] "
        "[dim](second look — confirm nothing sensitive):[/dim]\n"
    )
    table = Table(show_header=True, header_style="bold", box=None, padding=(0, 2))
    table.add_column("Tag", style="cyan")
    table.add_column("Original text (will appear unredacted)")
    for ph in keys:
        original = mapping[ph]
        display = original.replace("\n", "↵ ").replace("\r", "")
        if len(display) > max_len:
            display = display[: max_len - 1] + "…"
        table.add_row(ph, display)
    console.print(table)
    console.print()


def _checkbox_review(
    mapping: dict[str, str],
    *,
    console: Console,
    file_label: str | None,
    session: ReviewSession | None = None,
) -> list[str]:
    """Spacebar multi-select via questionary (all start unchecked)."""
    import questionary
    from questionary import Choice, Style

    from anonymizer.anonymize.debug_log import format_sources_chip

    if file_label:
        console.print(f"\n[bold]Review redactions — {file_label}[/bold]")
    else:
        console.print("\n[bold]Review redactions[/bold]")

    console.print(
        f"Found [cyan]{len(mapping)}[/cyan] unique redaction(s). "
        "[bold]Nothing is checked[/bold] — check only false positives to keep "
        "in clear text.\n"
    )
    console.print(
        "[dim]↑/↓ move · [cyan]space[/cyan] check/uncheck · "
        "[cyan]enter[/cyan] confirm · ctrl+c abort[/dim]\n"
    )

    by_ph = {f.placeholder: f for f in (session.findings if session else [])}

    def _title(ph: str) -> str:
        bits = [ph]
        f = by_ph.get(ph)
        if f is not None:
            chip = format_sources_chip(f.detector_sources)
            if chip:
                bits.append(f"[{chip}]")
        bits.append(_truncate_display(mapping[ph]))
        return "  ".join(bits)

    choices = [
        Choice(
            title=_title(ph),
            value=ph,
            checked=False,
        )
        for ph in sort_placeholders(mapping.keys())
    ]

    # Soft palette; noinherit + noreverse avoid full-line reverse/bg on checked rows.
    # Cursor (highlighted) uses magenta so the active line is easy to spot.
    style = Style(
        [
            ("qmark", "fg:#6cb6ff bold"),
            ("question", "bold"),
            ("answer", "fg:#6cb6ff"),
            ("pointer", "fg:#d2a8ff bold"),
            ("highlighted", "noinherit noreverse fg:#d2a8ff bold"),
            ("selected", "noinherit noreverse fg:#3fb950"),
            ("text", "noinherit noreverse fg:default"),
            ("instruction", "fg:#8b949e"),
            ("separator", "fg:#8b949e"),
        ]
    )

    try:
        selected = questionary.checkbox(
            "Keep in clear text (un-redact):",
            choices=choices,
            style=style,
            instruction="(space toggle, enter confirm)",
        ).ask()
    except KeyboardInterrupt:
        console.print("\n[yellow]Review cancelled.[/yellow]")
        raise SystemExit(USER_CANCEL_EXIT) from None

    # None = cancelled (Esc / Ctrl+C depending on version)
    if selected is None:
        console.print("[yellow]Aborted — no file written.[/yellow]")
        raise SystemExit(USER_CANCEL_EXIT)

    selected_list = list(selected or [])
    print_keep_clear_summary(mapping, selected_list, console=console)
    return selected_list


def _text_fallback_review(
    mapping: dict[str, str],
    *,
    console: Console,
    file_label: str | None,
) -> list[str]:
    """Legacy type-tags prompt if questionary is unavailable."""
    if file_label:
        console.print(f"\n[bold]Review redactions — {file_label}[/bold]")
    else:
        console.print("\n[bold]Review redactions[/bold]")

    console.print(
        f"Found [cyan]{len(mapping)}[/cyan] unique redaction(s). "
        "List below: tag → text from the original document.\n"
    )
    console.print(format_review_table(mapping))
    console.print(
        "\n[dim]Enter tags to KEEP in clear text (false positives), "
        "separated by spaces or commas.[/dim]"
    )
    console.print(
        "[dim]Examples: [cyan]ORG_2[/cyan]  or  [cyan][ORG_2][/cyan]  ·  "
        "empty line = accept all redactions  ·  [cyan]q[/cyan] = abort[/dim]"
    )

    try:
        line = console.input("[bold]>[/bold] ")
    except (EOFError, KeyboardInterrupt):
        console.print("\n[yellow]Review cancelled.[/yellow]")
        raise SystemExit(USER_CANCEL_EXIT) from None

    raw = (line or "").strip()
    if not raw:
        console.print("[dim]Keeping all redactions.[/dim]")
        return []
    if raw.casefold() in {"q", "quit", "abort"}:
        console.print("[yellow]Aborted — no file written.[/yellow]")
        raise SystemExit(USER_CANCEL_EXIT)
    if raw.casefold() in {"a", "all", "accept"}:
        console.print("[dim]Keeping all redactions.[/dim]")
        return []

    valid = set(mapping.keys())
    accepted, unknown = parse_reject_list(raw, valid)
    for u in unknown:
        console.print(f"[yellow]Unknown or invalid tag ignored:[/yellow] {u}")
    print_keep_clear_summary(mapping, accepted, console=console)
    return accepted


def resolve_review_surface(
    *,
    review: bool = False,
    review_cli: bool = False,
    review_window: bool = False,
    env: str | None = None,
) -> str | None:
    """Pick review UI surface: ``cli``, ``window``, or ``None`` if review is off.

    Priority: ``--review-cli`` → ``--review-window`` → ``ANONYMIZER_REVIEW`` →
    default **cli** when any review flag is set.

    Environment values: ``cli`` / ``terminal`` | ``window`` / ``gui`` / ``ui``.
    """
    if not (review or review_cli or review_window):
        return None
    if review_cli:
        return "cli"
    if review_window:
        return "window"
    raw = (
        env
        if env is not None
        else os.environ.get("ANONYMIZER_REVIEW", "")
    )
    val = str(raw).strip().lower()
    if val in {"cli", "terminal"}:
        return "cli"
    if val in {"window", "gui", "ui"}:
        return "window"
    # Default for plain --review: terminal checklist (predictable for CLI installs)
    return "cli"


@dataclass(frozen=True)
class ReviewRisk:
    """Shareability / residual-risk hints shown in the review window banner."""

    used_ocr: bool = False
    low_coverage_pages: tuple[int, ...] = ()
    image_count: int = 0
    image_pages: tuple[int, ...] = ()
    writing_native: bool = False
    residual_image_risk: bool = False

    def banner_lines(self) -> list[str]:
        lines: list[str] = []
        if self.used_ocr:
            low = ""
            if self.low_coverage_pages:
                preview = ", ".join(str(p) for p in self.low_coverage_pages[:6])
                more = (
                    f" (+{len(self.low_coverage_pages) - 6})"
                    if len(self.low_coverage_pages) > 6
                    else ""
                )
                low = f" Low-OCR pages: {preview}{more}."
            lines.append(
                "OCR-derived text — detection can miss glyphs; page images may "
                f"still show PII after native redaction.{low}"
            )
        if self.writing_native and (self.residual_image_risk or self.image_count):
            pages = ""
            if self.image_pages:
                preview = ", ".join(str(p) for p in self.image_pages[:8])
                more = (
                    f" (+{len(self.image_pages) - 8})"
                    if len(self.image_pages) > 8
                    else ""
                )
                pages = f" Pages with images: {preview}{more}."
            lines.append(
                f"{self.image_count} embedded image(s) — logos/letterheads are "
                f"not removed by text search unless letterhead redaction is on."
                f"{pages}"
            )
        return lines


def interactive_review(
    mapping: dict[str, str],
    *,
    console: Console | None = None,
    file_label: str | None = None,
    original_blocks: list[str] | None = None,
    force_cli: bool = False,
    surface: str | None = None,
    pre_keep_clear: Iterable[str] | None = None,
    learn_to: str | None = None,
    risk: ReviewRisk | None = None,
    hit_meta: dict[str, dict] | None = None,
    show_sources: bool = False,
    alias_surfaces: dict[str, list[str]] | None = None,
    redaction_spans: list[tuple[int, int, int, str, str]] | None = None,
) -> ReviewSession:
    """Interactive review: terminal checklist or document window.

    Returns a :class:`ReviewSession` after the user saves.
    Raises ``SystemExit(USER_CANCEL_EXIT)`` (130) if the user aborts.

    Parameters
    ----------
    original_blocks
        Pre-anonymization block texts (required for accurate add/remove apply).
        If omitted, empty blocks are used and only the mapping list is reviewed.
    force_cli
        Deprecated alias: if True, force terminal checklist. Prefer ``surface``.
    surface
        ``"cli"`` (terminal checklist, default) or ``"window"`` (Tk document UI).
        GUIs should pass ``"window"``; plain CLI ``--review`` uses ``"cli"``.
    pre_keep_clear
        Placeholders already rejected (e.g. from ``--reject``) start unchecked.
    hit_meta / show_sources
        When ``show_sources`` (debug provenance), attach detector chips to findings.
    alias_surfaces
        Placeholder → linked cleartext (inflections, short names, case
        variants, org stems). Omitted callers keep one surface per finding.
    redaction_spans
        Engine replacements replayed on accept-all. See
        :meth:`ReviewSession.from_mapping`.
    """
    console = console or Console(stderr=True)
    blocks = list(original_blocks or [])

    if not mapping and not blocks:
        console.print("[dim]No redactions to review.[/dim]")
        return ReviewSession.from_mapping(blocks, {})

    session = ReviewSession.from_mapping(
        blocks,
        mapping,
        pre_keep_clear=pre_keep_clear,
        hit_meta=hit_meta,
        show_sources=show_sources,
        alias_surfaces=alias_surfaces,
        redaction_spans=redaction_spans,
    )

    if not session.findings:
        console.print("[dim]No redactions to review.[/dim]")
        return session

    use_surface = "cli" if force_cli else (surface or "cli")
    use_surface = str(use_surface).strip().lower()
    if use_surface not in {"cli", "window"}:
        use_surface = "cli"

    if use_surface == "window":
        try:
            from anonymizer.gui.review_window import display_available, run_review_window
        except Exception as exc:  # pragma: no cover - missing tk
            raise SystemExit(
                "Error: --review-window requires tkinter (desktop GUI support).\n"
                f"Details: {exc}\n"
                "Use plain --review for the terminal checklist, or install a "
                "Python build with tkinter."
            ) from exc

        if not display_available():
            raise SystemExit(
                "Error: --review-window requires a desktop display.\n"
                "Use plain --review for the terminal checklist, "
                "or run from a graphical session."
            )

        try:
            console.print(
                "[dim]Opening review window "
                "(toggle false positives, select text to add redactions)…[/dim]"
            )
            finished = run_review_window(
                session,
                file_label=file_label,
                learn_to=learn_to,
                risk=risk,
            )
        except SystemExit:
            raise
        except Exception as exc:  # pragma: no cover - UI env issues
            raise SystemExit(
                f"Error: review window failed ({exc}).\n"
                "Use plain --review for the terminal checklist."
            ) from exc

        if finished is None:
            console.print("[yellow]Review cancelled — no file written.[/yellow]")
            raise SystemExit(USER_CANCEL_EXIT)
        kept = finished.keep_clear_placeholders()
        if kept:
            print_keep_clear_summary(
                {f.placeholder: f.original for f in finished.findings},
                kept,
                console=console,
            )
        taught = getattr(finished, "taught_path", None)
        if taught:
            counts = getattr(finished, "taught_counts", None)
            extra = ""
            if counts:
                extra = f" ({counts[0]} allow, {counts[1]} deny)"
            console.print(f"[dim]Taught template{extra} → {taught}[/dim]")
        return finished

    # Terminal checklist (default for CLI --review)
    try:
        import questionary  # noqa: F401

        has_q = True
    except ImportError:
        has_q = False

    if has_q:
        keep = _checkbox_review(
            mapping,
            console=console,
            file_label=file_label,
            session=session,
        )
    else:
        console.print(
            "[yellow]Note:[/yellow] install [bold]questionary[/bold] for "
            "spacebar checkbox review; falling back to typing tags."
        )
        keep = _text_fallback_review(
            mapping, console=console, file_label=file_label
        )
    for ph in keep:
        session.set_enabled(ph, False)
    return session


def require_review_capable(surface: str) -> None:
    """Exit if the chosen review surface cannot run in this environment."""
    surface = (surface or "cli").strip().lower()
    if surface == "window":
        tk_err: str | None = None
        try:
            from anonymizer.gui.review_window import display_available, tk as _tk

            if _tk is not None and display_available():
                return
            if _tk is None:
                tk_err = "tkinter is not importable in this Python"
        except Exception as exc:
            tk_err = str(exc)

        if sys.platform == "darwin":
            hint = (
                "On macOS Homebrew installs, tkinter is a separate package:\n"
                "  brew install python-tk@3.12\n"
                "  brew reinstall anonymizer   # if the CLI was installed via brew\n"
                "Then retry from the Anonymizer app (Review) or:\n"
                "  anonymize FILE --review-window"
            )
        elif sys.platform == "win32":
            hint = (
                "On Windows Setup installs, reinstall the latest Anonymizer-Setup "
                "(runtime must include tkinter). For from-source installs, use a full "
                "python.org Python with Tcl/Tk, then reinstall anonymizer."
            )
        else:
            hint = (
                "Install tkinter for your Python (e.g. python3-tk) "
                "and ensure a display is available."
            )
        detail = f"\nDetails: {tk_err}" if tk_err else ""
        raise SystemExit(
            "Error: --review-window requires a working tkinter (desktop GUI).\n"
            f"{hint}\n"
            "Or use plain --review for the terminal checklist."
            f"{detail}"
        )
    # cli surface
    if not sys.stdin.isatty():
        raise SystemExit(
            "Error: --review requires an interactive terminal.\n"
            "Use --reject ORG_1,PHONE_2 for non-interactive un-redaction, "
            "--review-window in a desktop GUI, or omit --review."
        )


def require_tty_for_review(*, allow_gui: bool = True) -> None:
    """Backward-compatible gate used by older call sites.

    Prefer :func:`require_review_capable` with an explicit surface.
    """
    if allow_gui:
        try:
            from anonymizer.gui.review_window import display_available

            if display_available():
                return
        except Exception:
            pass
    if not sys.stdin.isatty():
        raise SystemExit(
            "Error: --review requires an interactive terminal or desktop display.\n"
            "Use --reject ORG_1,PHONE_2 for non-interactive un-redaction, "
            "--review-cli on a TTY, or omit --review."
        )
