"""Stable entity → placeholder mapping within a document."""

from __future__ import annotations

import re
from dataclasses import dataclass, field


_WS_RE = re.compile(r"\s+")

# Presidio / custom types → short placeholder labels
TYPE_LABELS: dict[str, str] = {
    "PERSON": "PERSON",
    "ORG": "ORG",
    "ORGANIZATION": "ORG",
    "EMAIL_ADDRESS": "EMAIL",
    "PHONE_NUMBER": "PHONE",
    "LOCATION": "LOCATION",
    "LOC": "LOCATION",
    "GPE": "LOCATION",
    "STREET": "STREET",
    "CITY": "CITY",
    "DATE_TIME": "DATE",
    "IP_ADDRESS": "IP",
    "CREDIT_CARD": "CREDIT_CARD",
    "IBAN_CODE": "IBAN",
    "US_SSN": "US_SSN",
    "US_DRIVER_LICENSE": "US_DL",
    "NRP": "NRP",
    "FI_HETU": "FI_HETU",
    "FI_BUSINESS_ID": "FI_BUSINESS_ID",
    # VAT / ALV: VAT_FI_n  e.g. FI28567738 → [VAT_FI_1]
    "FI_VAT": "VAT_FI",
    # Plates: PLATE_{COUNTRY}_{n}  e.g. Finnish ABC-123 → [PLATE_FI_1]
    "FI_LICENSE_PLATE": "PLATE_FI",
    # Broader EU/US/generic → [PLATE_n]
    "LICENSE_PLATE": "PLATE",
    "FI_POSTAL_CODE": "POSTAL",
    "VEHICLE_VIN": "VIN",
    "URL": "URL",
    "CUSTOM": "CUSTOM",
}


def normalize_entity_text(text: str) -> str:
    return _WS_RE.sub(" ", text.strip()).casefold()


def placeholder_label(
    entity_type: str,
    registry: object | None = None,
) -> str:
    """Return placeholder type label (e.g. PERSON, PLATE_FI).

    Vehicle plates use ``PLATE_{COUNTRYCODE}`` so numbers look like
    ``[PLATE_FI_1]``. Unknown plate entities named ``XX_LICENSE_PLATE``
    map to ``PLATE_XX`` automatically.

    Optional *registry* is an :class:`~anonymizer.anonymize.entity_types.EntityTypeRegistry`
    (used when custom plugins register labels).
    """
    if registry is not None and hasattr(registry, "label_for"):
        return registry.label_for(entity_type)  # type: ignore[no-any-return]
    key = entity_type.upper()
    if key in TYPE_LABELS:
        return TYPE_LABELS[key]
    # e.g. SE_LICENSE_PLATE → PLATE_SE
    if key.endswith("_LICENSE_PLATE"):
        country = key[: -len("_LICENSE_PLATE")]
        if country:
            return f"PLATE_{country}"
    return key


@dataclass
class EntityMap:
    """Assigns stable placeholders like [PERSON_1] per normalized surface form."""

    _counters: dict[str, int] = field(default_factory=dict)
    # (label, normalized_text) -> placeholder
    _forward: dict[tuple[str, str], str] = field(default_factory=dict)
    # placeholder -> original first-seen text
    reverse: dict[str, str] = field(default_factory=dict)
    # placeholder -> other surfaces that must be scrubbed in the native file
    extra_clears: dict[str, list[str]] = field(default_factory=dict)

    # Optional EntityTypeRegistry for custom plugin labels
    registry: object | None = None

    def get_or_assign(self, entity_type: str, text: str) -> str:
        label = placeholder_label(entity_type, self.registry)
        key = (label, normalize_entity_text(text))
        if key in self._forward:
            return self._forward[key]
        n = self._counters.get(label, 0) + 1
        self._counters[label] = n
        placeholder = f"[{label}_{n}]"
        self._forward[key] = placeholder
        self.reverse[placeholder] = text
        return placeholder

    def bind_equivalent(
        self,
        entity_type: str,
        primary: str,
        aliases: list[str] | tuple[str, ...] | None = None,
    ) -> str:
        """Map *aliases* to the same placeholder as *primary* (one party, many surfaces)."""
        ph = self.get_or_assign(entity_type, primary)
        label = placeholder_label(entity_type, self.registry)
        primary_key = normalize_entity_text(self.reverse.get(ph, primary))
        for raw in aliases or []:
            a = (raw or "").strip()
            if not a:
                continue
            key = (label, normalize_entity_text(a))
            self._forward[key] = ph
            if key[1] == primary_key:
                continue
            bucket = self.extra_clears.setdefault(ph, [])
            if a not in bucket:
                bucket.append(a)
        return ph

    def counts_by_type(self) -> dict[str, int]:
        """Count unique entities assigned per placeholder label."""
        counts: dict[str, int] = {}
        for (label, _), _ in self._forward.items():
            counts[label] = counts.get(label, 0) + 1
        return counts


_PLACEHOLDER_RE = re.compile(r"^\[([A-Z][A-Z0-9_]*)_(\d+)\]$")


def extend_mapping_with_phones(
    mapping: dict[str, str],
    phones: list[str],
) -> dict[str, str]:
    """Add phone surfaces to *mapping* for native scrub (no body rewrite).

    Used when PDF footer chrome containing ``Puh: …`` was stripped from the
    Markdown extract but must still be redacted in the native PDF/DOCX.
    """
    if not phones:
        return mapping
    out = dict(mapping)
    seen_norm = {normalize_entity_text(v) for v in out.values()}
    # Also match by digits-only so "09 478…" and "09478…" collide
    seen_digits = {re.sub(r"\D", "", v) for v in out.values() if re.search(r"\d", v)}
    max_n = 0
    for ph in out:
        m = _PLACEHOLDER_RE.match(ph)
        if m and m.group(1) == "PHONE":
            max_n = max(max_n, int(m.group(2)))
    for raw in phones:
        surface = (raw or "").strip()
        if not surface:
            continue
        key = normalize_entity_text(surface)
        digits = re.sub(r"\D", "", surface)
        if key in seen_norm or (digits and digits in seen_digits):
            continue
        max_n += 1
        ph = f"[PHONE_{max_n}]"
        out[ph] = surface
        seen_norm.add(key)
        if digits:
            seen_digits.add(digits)
    return out
