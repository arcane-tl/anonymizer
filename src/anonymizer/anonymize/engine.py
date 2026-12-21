"""Presidio + spaCy anonymization with stable placeholders."""

from __future__ import annotations

import logging
import re
from functools import lru_cache
from typing import Iterable

from presidio_analyzer import AnalyzerEngine, RecognizerRegistry, RecognizerResult
from presidio_analyzer.nlp_engine import NlpEngineProvider

from anonymizer.anonymize.config import (
    SPACY_FALLBACKS,
    SPACY_MODELS,
    AnonymizerConfig,
)
from anonymizer.anonymize.entity_types import EntityTypeRegistry, builtin_entity_registry
from anonymizer.anonymize.domain_lexicon import (
    COMMERCIAL_LOC_SUFFIX,
    CONTRACT_ROLES,
    DOC_TITLE_TAILS,
    LEGAL_PHRASES,
    ORG_ROLE_PREFIXES,
    LexiconView,
    builtin_lexicon,
    is_contract_role_surface,
    is_legal_phrase_surface,
    is_weak_org_stem,
    tokens_all_domain_noise,
)
from anonymizer.anonymize.language import resolve_language
from anonymizer.anonymize.mapping import (
    EntityMap,
    normalize_entity_text,
    placeholder_label,
)
from anonymizer.anonymize.org_stems import (
    collect_stems_from_results,
    expand_org_stems_in_text,
    find_org_alias_bindings,
    merge_stems_with_aliases,
)
from anonymizer.anonymize.recognizers.brand_org import BrandOrgRecognizer
from anonymizer.anonymize.recognizers.company import CompanyRecognizer
from anonymizer.anonymize.recognizers.fi_business_id import FiBusinessIdRecognizer
from anonymizer.anonymize.recognizers.fi_hetu import FiHetuRecognizer
from anonymizer.anonymize.recognizers.fi_phone import FiPhoneRecognizer
from anonymizer.anonymize.recognizers.fi_plate import FiPlateRecognizer
from anonymizer.anonymize.recognizers.fi_postal import FiPostalCodeRecognizer
from anonymizer.anonymize.recognizers.fi_vat import FiVatRecognizer
from anonymizer.anonymize.recognizers.license_plate import LicensePlateRecognizer
from anonymizer.anonymize.recognizers.person_name import PersonNameRecognizer
from anonymizer.anonymize.recognizers.street import StreetRecognizer
from anonymizer.anonymize.recognizers.url import WebUrlRecognizer
from anonymizer.anonymize.recognizers.vin import VehicleVinRecognizer
from anonymizer.extract.text_repair import is_real_web_url, repair_text_artifacts
from anonymizer.models import AnonymizeResult, EntityHit, LanguageDecision

logger = logging.getLogger(__name__)

# spaCy label → Presidio entity type (PRODUCT → ORG is opt-in via config)
_SPACY_LABEL_MAP_BASE = {
    "PERSON": "PERSON",
    "PER": "PERSON",
    "ORG": "ORG",
    "ORGANIZATION": "ORG",
    "LOC": "LOCATION",
    "GPE": "LOCATION",
    "LOCATION": "LOCATION",
    "FAC": "LOCATION",
    "NORP": "NRP",
}


def _spacy_label_map(*, map_product_to_org: bool = False) -> dict[str, str]:
    m = dict(_SPACY_LABEL_MAP_BASE)
    if map_product_to_org:
        m["PRODUCT"] = "ORG"
    return m


# Back-compat alias used by tests / probes that expect PRODUCT→ORG historically
_SPACY_LABEL_MAP = {**_SPACY_LABEL_MAP_BASE, "PRODUCT": "ORG"}

# Neighbor cues that justify a single-token PERSON (not a person catalog)
_PERSON_CONTEXT_CUES = frozenset(
    {
        "nimi",
        "allekirjoitus",
        "allekirjoittaja",
        "yhteyshenkilö",
        "yhteyshenkilo",
        "name",
        "signer",
        "signature",
        "contact",
        "kontakt",
        "underskrift",
    }
)
_EMAIL_SHAPE = re.compile(r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}", re.I)
_PHONE_SHAPE = re.compile(r"\+?\d[\d\s\-()]{6,}\d")
_HETU_SHAPE = re.compile(
    r"\b\d{6}[-+A]\d{3}[\dA-Z]\b",
    re.I,
)
# Neighbor window for PERSON context + legal boilerplate cues
_BOILERPLATE_WINDOW = 64


def _resolve_spacy_model(
    lang: str, overrides: dict[str, str] | None = None
) -> str:
    import spacy

    overrides = overrides or {}
    primary = overrides.get(lang) or SPACY_MODELS.get(lang)
    if not primary:
        raise RuntimeError(
            f"No spaCy model configured for language '{lang}'. "
            f"Known: {', '.join(sorted(SPACY_MODELS))} "
            f"(or set spacy_models: in config)."
        )
    candidates = [primary, *SPACY_FALLBACKS.get(lang, [])]
    # Dedupe while preserving order
    seen: set[str] = set()
    ordered: list[str] = []
    for name in candidates:
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    for name in ordered:
        try:
            spacy.load(name)
            return name
        except OSError:
            continue
    raise RuntimeError(
        f"No spaCy model found for language '{lang}'. Tried: {ordered}. "
        f"Install with: python -m spacy download {primary}"
    )


def _builtin_recognizer_classes() -> list[type]:
    return [
        FiHetuRecognizer,
        FiBusinessIdRecognizer,
        FiVatRecognizer,
        FiPhoneRecognizer,
        FiPlateRecognizer,
        LicensePlateRecognizer,
        FiPostalCodeRecognizer,
        WebUrlRecognizer,
        StreetRecognizer,
        CompanyRecognizer,
        BrandOrgRecognizer,
        VehicleVinRecognizer,
        PersonNameRecognizer,
    ]


@lru_cache(maxsize=4)
def _pattern_analyzer_cached(plugin_key: str = "") -> AnalyzerEngine:
    """
    English Presidio engine used for language-agnostic pattern recognizers
    (email, phone, IBAN, cards) plus Finnish custom ID recognizers.
    NER from this engine is used only when 'en' is in nlp_passes.

    *plugin_key* busts the cache when custom plugins are configured (plugins
    themselves are run via standalone analyze, not this registry).
    """
    del plugin_key  # cache key only
    model_name = _resolve_spacy_model("en")
    configuration = {
        "nlp_engine_name": "spacy",
        "models": [{"lang_code": "en", "model_name": model_name}],
    }
    provider = NlpEngineProvider(nlp_configuration=configuration)
    nlp_engine = provider.create_engine()
    registry = RecognizerRegistry(supported_languages=["en"])
    registry.load_predefined_recognizers(nlp_engine=nlp_engine, languages=["en"])
    # Plate recognizers are language-gated in _standalone_pattern_recognizers
    # (FI vs EN) — do not register them on this always-on EN Presidio engine.
    for Rec in (
        FiHetuRecognizer,
        FiBusinessIdRecognizer,
        FiPhoneRecognizer,
        FiPostalCodeRecognizer,
        WebUrlRecognizer,
        StreetRecognizer,
        CompanyRecognizer,
        BrandOrgRecognizer,
    ):
        rec = Rec()
        rec.supported_language = "en"
        registry.add_recognizer(rec)
    return AnalyzerEngine(
        nlp_engine=nlp_engine,
        registry=registry,
        supported_languages=["en"],
    )


def _pattern_analyzer(config: AnonymizerConfig | None = None) -> AnalyzerEngine:
    key = ""
    if config is not None and config.plugin_recognizers:
        key = f"plugins:{len(config.plugin_recognizers)}"
    return _pattern_analyzer_cached(key)


@lru_cache(maxsize=8)
def _spacy_nlp(lang: str, model_override: str = ""):
    import spacy

    overrides = {lang: model_override} if model_override else None
    return spacy.load(_resolve_spacy_model(lang, overrides))


# Role prefixes for span trimming (domain lexicon)
_ORG_ROLE_PREFIXES = ORG_ROLE_PREFIXES

_LEGAL_FORM_RE = re.compile(
    r"(?i)\b(oyj|oy|abp|ab|ky|ltd|limited|inc|corp|llc|llp|gmbh|plc)\b"
)


def _trim_spacy_org_span_with_doc(doc, start: int, end: int) -> tuple[int, int]:
    """Drop leading function-word / role tokens from an ORG span."""
    # Tokens that overlap [start, end)
    span_tokens = [t for t in doc if t.idx < end and t.idx + len(t) > start]
    if len(span_tokens) < 2:
        return start, end
    i = 0
    while i < len(span_tokens) - 1:
        tok = span_tokens[i]
        if tok.is_space or tok.is_punct:
            i += 1
            continue
        if tok.pos_ in {
            "DET",
            "ADP",
            "VERB",
            "AUX",
            "PART",
            "SCONJ",
            "CCONJ",
            "ADV",
            "PRON",
            "INTJ",
        }:
            i += 1
            continue
        if tok.is_stop and tok.pos_ not in {"PROPN", "NOUN", "ADJ"}:
            i += 1
            continue
        # "Client ACME …", "Toimittaja NORDIC …" — surface role, any POS
        if tok.text.casefold() in _ORG_ROLE_PREFIXES:
            i += 1
            continue
        break
    if i == 0:
        return start, end
    new_start = span_tokens[i].idx
    if new_start >= end:
        return start, end
    return new_start, end


_DOC_TITLE_TAILS = DOC_TITLE_TAILS
_CONTRACT_ROLES = CONTRACT_ROLES
_LEGAL_PHRASES = LEGAL_PHRASES
_COMMERCIAL_LOC_SUFFIX = COMMERCIAL_LOC_SUFFIX


def _is_contract_role_surface(surface: str) -> bool:
    return is_contract_role_surface(surface)


def _is_all_caps_section_header(surface: str) -> bool:
    """Multi-word ALL-CAPS titles without legal form → section headers, not ORG.

    Keeps 2-token brands (SILVER PINE, COPPER LAKE); drops 3+ token headers and
    titles with joiners (JA/AND) or commercial legalish tokens.
    """
    s = surface.strip()
    if _LEGAL_FORM_RE.search(s):
        return False
    tokens = s.split()
    if len(tokens) < 2:
        return False
    letters = [c for c in s if c.isalpha()]
    if len(letters) < 6:
        return False
    upper = sum(1 for c in letters if c.isupper())
    if upper / len(letters) < 0.9:
        return False
    joiners = {"ja", "and", "of", "tai", "se", "the", "for", "to", "-"}
    low = [t.casefold().strip(".,;:-") for t in tokens]
    if len(tokens) >= 3 or any(t in joiners for t in low):
        return True
    if any(t in _DOC_TITLE_TAILS for t in low):
        return True
    return False


def _looks_like_legal_boilerplate_org(nlp, surface: str) -> bool:
    """True for dictionary legal phrases mis-tagged as ORG (no legal-form suffix)."""
    if _LEGAL_FORM_RE.search(surface):
        return False
    surface = surface.strip()
    if not surface or "\n" in surface:
        return True
    if _is_contract_role_surface(surface):
        return True
    if surface.casefold() in _LEGAL_PHRASES:
        return True
    if _is_all_caps_section_header(surface):
        return True
    # Tiny ALL-CAPS acronyms (PDF, MOU, LOI, ATP) — not reliable ORG alone
    if surface.isupper() and 2 <= len(surface) <= 4 and " " not in surface:
        return True
    tokens = surface.split()
    if tokens and tokens[-1].casefold().strip(".,;:'\"") in _DOC_TITLE_TAILS:
        return True
    # "Virheellinen Leasingkohde" style section titles
    if re.search(r"(?i)\b(leasingkohde|sopimus|sopimusehdot)\b", surface):
        if not _LEGAL_FORM_RE.search(surface):
            return True
    # Geo compounds ("England and Wales") — LOCATION/GPE, not ORG
    if re.search(r"(?i)\band\b", surface):
        try:
            geo = nlp(surface)
            if any(e.label_.upper() in {"GPE", "LOC", "LOCATION"} for e in geo.ents):
                return True
        except Exception:
            pass
    try:
        probe = nlp(surface.casefold())
    except Exception:
        return False
    content = [t for t in probe if not t.is_space and not t.is_punct]
    if not content:
        return True
    # "letter of intent", "initial delivery date", "basics of contract law"
    if all(t.pos_ in {"NOUN", "ADJ", "ADP", "DET", "CCONJ", "VERB", "ADV"} for t in content):
        if not any(e.label_.upper() in {"ORG", "PRODUCT"} for e in probe.ents):
            return True
    # "X of Y" collocations with only common words
    if re.search(r"(?i)\bof\b", surface) and not any(
        e.label_.upper() in {"ORG", "PRODUCT"} for e in probe.ents
    ):
        if all(not t.is_oov for t in content):
            return True
    return False


def _looks_like_false_location(
    surface: str, lexicon: LexiconView | None = None
) -> bool:
    """Commercial field names mis-tagged as LOCATION/CITY."""
    lex = lexicon or builtin_lexicon()
    s = surface.strip()
    if not s:
        return True
    if lex.commercial_loc_suffix.search(s) or _COMMERCIAL_LOC_SUFFIX.search(s):
        return True
    if len(s) > 18 and " " not in s and "-" not in s and s[0].isupper():
        # Long single-token compounds (Ylikilometriveloitus)
        if re.search(
            r"(?i)(veloitus|maksu|palkkio|raja|kilometri|omavastuu|vakuutus)", s
        ):
            return True
    return False


def _looks_like_false_person(
    nlp, surface: str, span_toks, lexicon: LexiconView | None = None
) -> bool:
    """Drop capitalised common nouns / legal roles mis-tagged as PERSON."""
    lex = lexicon or builtin_lexicon()
    surface = surface.strip()
    if not surface:
        return True
    # Formal names are capitalised; "lien" mid-clause is not a name
    if surface == surface.casefold():
        return True
    if is_contract_role_surface(surface, lex) or is_legal_phrase_surface(surface, lex):
        return True
    toks = [t.strip(".,;:'\"") for t in surface.split() if t.strip(".,;:'\"")]
    # Multi-token: all role/legalish/formish → not a person name
    if len(toks) >= 2 and tokens_all_domain_noise(toks, lex):
        return True
    if len(span_toks) != 1 and len(toks) != 1:
        # Keep multi-token Title Case with at least one non-domain token
        return False
    try:
        probe = nlp(surface.casefold())
    except Exception:
        return False
    if not probe:
        return False
    # "manuscript" → NOUN; real given names stay PERSON/PROPN when lowercased
    t0 = next((t for t in probe if not t.is_space and not t.is_punct), None)
    if t0 is None:
        return True
    if t0.pos_ in {"NOUN", "VERB", "ADJ", "ADV"} and not any(
        e.label_.upper() in {"PERSON", "PER"} for e in probe.ents
    ):
        return True
    return False


def _person_context_ok(text: str, start: int, end: int) -> bool:
    """Single-token PERSON needs email/phone/hetu or a name/signer label nearby."""
    left = text[max(0, start - _BOILERPLATE_WINDOW) : start]
    right = text[end : min(len(text), end + _BOILERPLATE_WINDOW)]
    window = f"{left} {right}"
    if _EMAIL_SHAPE.search(window) or _PHONE_SHAPE.search(window) or _HETU_SHAPE.search(
        window
    ):
        return True
    for raw in re.findall(r"[\wÅÄÖåäö-]+", window.casefold(), flags=re.UNICODE):
        if raw.strip("-") in _PERSON_CONTEXT_CUES:
            return True
    return False


def _is_pre_ner_skip_line(line: str, allowlist_folded: set[str] | None = None) -> bool:
    """Form labels / ALL-CAPS rows — spaCy is sentence-trained; skip these lines."""
    s = line.strip()
    if not s:
        return False
    if len(s) <= 48 and s.endswith(":"):
        return True
    folded = s.casefold().rstrip(":")
    if allowlist_folded and folded in allowlist_folded:
        return True
    letters = [c for c in s if c.isalpha()]
    if len(letters) >= 4 and len(s) <= 64:
        upper = sum(1 for c in letters if c.isupper())
        if upper / len(letters) >= 0.9 and " " not in s.strip():
            # Single ALL-CAPS token row (REKISTERI, PDF, …)
            return True
        if upper / len(letters) >= 0.9 and len(s.split()) <= 4 and not _LEGAL_FORM_RE.search(
            s
        ):
            return True
    return False


def _blank_pre_ner_noise(
    text: str, allowlist: list[str] | None = None
) -> str:
    """Replace label-like lines with spaces (offsets preserved)."""
    allow_folded = {a.strip().casefold().rstrip(":") for a in (allowlist or []) if a}
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        body_end = len(line.rstrip("\r\n"))
        body = line[:body_end]
        nl = line[body_end:]
        if _is_pre_ner_skip_line(body, allow_folded):
            out.append((" " * len(body)) + nl)
        else:
            out.append(line)
    return "".join(out)


def _ner_segment_spans(text: str) -> list[tuple[int, int]]:
    """Split into paragraph / line-ish spans for spaCy (project back to doc)."""
    spans: list[tuple[int, int]] = []
    n = len(text)
    i = 0
    while i < n:
        while i < n and text[i] in "\n\r":
            i += 1
        if i >= n:
            break
        # Prefer blank-line paragraphs; else accumulate ~2–4 lines
        j = i
        lines = 0
        while j < n:
            if text[j] == "\n":
                lines += 1
                if j + 1 < n and text[j + 1] == "\n":
                    j += 1
                    break
                if lines >= 4:
                    break
            j += 1
        # trim trailing newlines from segment end
        end = j
        while end > i and text[end - 1] in "\n\r":
            end -= 1
        if end > i and text[i:end].strip():
            spans.append((i, end))
        i = j if j > i else i + 1
    if not spans and text.strip():
        spans.append((0, len(text)))
    return spans


def _spacy_ner_results(
    text: str,
    lang: str,
    entities: list[str],
    score: float = 0.75,
    *,
    model_override: str = "",
    map_product_to_org: bool = False,
    allowlist: list[str] | None = None,
) -> list[RecognizerResult]:
    """Neural NER layer (spaCy). No hard-coded entity catalogs."""
    from anonymizer.anonymize.ner_meta import (
        META_LANG,
        META_POS,
        META_SINGLE_TOKEN,
        META_SOURCE,
        META_SPACY_LABEL,
        META_VOIKKO_ETUNIMI,
        set_meta,
    )
    from anonymizer.anonymize.voikko_fi import (
        all_tokens_common_finnish,
        is_common_finnish_word,
        is_finnish_given_name,
    )

    try:
        nlp = _spacy_nlp(lang, model_override)
    except Exception as exc:
        logger.warning("spaCy load failed for %s: %s", lang, exc)
        return []
    if not text.strip():
        return []
    if len(text) > nlp.max_length:
        logger.warning("Text length %s exceeds spaCy max; truncating", len(text))
        text = text[: nlp.max_length]

    blanked = _blank_pre_ner_noise(text, allowlist)
    label_map = _spacy_label_map(map_product_to_org=map_product_to_org)
    wanted = set(entities)
    results: list[RecognizerResult] = []

    for seg_start, seg_end in _ner_segment_spans(blanked):
        segment = blanked[seg_start:seg_end]
        if not segment.strip():
            continue
        doc = nlp(segment)
        for ent in doc.ents:
            mapped = label_map.get(ent.label_.upper())
            if not mapped:
                continue
            if wanted and mapped not in wanted:
                continue
            start = seg_start + ent.start_char
            end = seg_start + ent.end_char
            surface = text[start:end]
            # Clip multi-line NER spans to the first line
            if "\n" in surface or "\r" in surface:
                first = re.split(r"[\r\n]+", surface, maxsplit=1)[0].rstrip(" \t-–—:;")
                if not first.strip():
                    continue
                end = start + len(first)
                surface = text[start:end]
                if not surface.strip():
                    continue
            # Skip if the span sits on a blanked (label) line
            if not blanked[start:end].strip():
                continue
            span_toks = [
                t
                for t in doc
                if t.idx >= ent.start_char
                and t.idx < ent.end_char
                and not t.is_space
                and not t.is_punct
            ]
            if mapped == "ORG":
                local_start, local_end = _trim_spacy_org_span_with_doc(
                    doc, ent.start_char, ent.end_char
                )
                start = seg_start + local_start
                end = seg_start + local_end
                if start >= end or not text[start:end].strip():
                    continue
                surface = text[start:end]
                if "\n" in surface or "\r" in surface:
                    continue
                if not blanked[start:end].strip():
                    continue
                span_toks = [
                    t
                    for t in doc
                    if t.idx >= local_start
                    and t.idx < local_end
                    and not t.is_space
                    and not t.is_punct
                ]
                if len(span_toks) == 1 and span_toks[0].pos_ in {
                    "NOUN",
                    "ADJ",
                    "VERB",
                    "SCONJ",
                    "X",
                }:
                    continue
                if span_toks and not any(t.pos_ == "PROPN" for t in span_toks):
                    if not _LEGAL_FORM_RE.search(surface):
                        continue
                if _looks_like_legal_boilerplate_org(nlp, surface):
                    continue
                # Voikko: common FI word(s) without legal form → drop weak ORG
                if lang == "fi" and not _LEGAL_FORM_RE.search(surface):
                    if len(span_toks) == 1:
                        common = is_common_finnish_word(surface)
                        if common is True:
                            continue
                    elif len(span_toks) >= 2:
                        tok_texts = [t.text for t in span_toks]
                        if all_tokens_common_finnish(tok_texts) is True:
                            continue
            if mapped in {"LOCATION", "CITY"}:
                if _looks_like_false_location(surface):
                    continue
                # Voikko: single-token common word (not paikannimi) → drop
                if lang == "fi" and len(span_toks) == 1:
                    common = is_common_finnish_word(surface)
                    if common is True:
                        continue
            given_name = False
            if mapped == "PERSON":
                # Voikko etunimi keeps a lone Finnish given name even when the
                # tagger calls it a noun or there is no contact-label neighbor.
                # Surnames and ordinary words still use the filters below.
                if lang == "fi" and len(span_toks) == 1:
                    given_name = is_finnish_given_name(surface) is True
                if given_name:
                    if _is_contract_role_surface(surface):
                        continue
                    if is_common_finnish_word(surface) is True:
                        continue
                else:
                    if span_toks and not any(t.pos_ == "PROPN" for t in span_toks):
                        continue
                    if len(span_toks) == 1 and span_toks[0].pos_ in {"NOUN", "ADJ", "VERB"}:
                        continue
                    if _looks_like_false_person(nlp, surface, span_toks):
                        continue
                    if _is_contract_role_surface(surface):
                        continue
                    propn_n = sum(1 for t in span_toks if t.pos_ == "PROPN")
                    if len(span_toks) == 1 or propn_n < 2:
                        # Single-token (or single PROPN) needs context; else drop
                        if not _person_context_ok(text, start, end):
                            continue
                        if lang == "fi":
                            common = is_common_finnish_word(surface)
                            if common is True:
                                continue
            pos_tags = [t.pos_ for t in span_toks]
            single = len(span_toks) <= 1
            rr = RecognizerResult(
                entity_type=mapped,
                start=start,
                end=end,
                score=score,
            )
            set_meta(
                rr,
                **{
                    META_SOURCE: f"spacy:{lang}",
                    META_POS: pos_tags,
                    META_SINGLE_TOKEN: single,
                    META_SPACY_LABEL: ent.label_.upper(),
                    META_LANG: lang,
                    META_VOIKKO_ETUNIMI: True if given_name else None,
                },
            )
            results.append(rr)
    return results


# Presidio's context-free international phones often score ~0.4; default
# score_threshold is 0.5, which silently drops unlabeled +1 / +44 numbers.
_PHONE_LOW_CONFIDENCE_FLOOR = 0.4


def _is_y_tunnus_like_phone_fp(surface: str) -> bool:
    """Y-tunnus ``1234567-8`` is a common Presidio PHONE false positive."""
    return bool(re.fullmatch(r"\d{7}-\d", surface.strip()))


def _looks_like_international_phone(surface: str) -> bool:
    """Shape check for low-confidence Presidio PHONE hits (not FI-national)."""
    s = surface.strip()
    if not s or _is_y_tunnus_like_phone_fp(s):
        return False
    # Date-like runs: 2025-01-01-11
    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        return False
    digits = re.sub(r"\D", "", s)
    if not (10 <= len(digits) <= 15):
        return False
    if s.startswith("+"):
        return True
    # National-style with separators: (415) 555-0199
    if re.search(r"[\s\-()./]", s):
        return True
    return False


def _keep_pattern_result(
    r: RecognizerResult,
    text: str,
    score_threshold: float,
) -> bool:
    """Filter Presidio hits; allow validated low-score international phones."""
    if r.entity_type == "URL":
        return is_real_web_url(text[r.start : r.end])
    if r.entity_type != "PHONE_NUMBER":
        return r.score >= score_threshold
    surface = text[r.start : r.end]
    if _is_y_tunnus_like_phone_fp(surface):
        return False
    if r.score >= score_threshold:
        return True
    # Low-confidence band: only keep plausible international-style numbers
    return (
        r.score >= _PHONE_LOW_CONFIDENCE_FLOOR
        and _looks_like_international_phone(surface)
    )


def _pattern_results(
    text: str,
    entities: list[str],
    score_threshold: float,
    include_ner: bool,
    *,
    config: AnonymizerConfig | None = None,
    nlp_passes: list[str] | None = None,
) -> list[RecognizerResult]:
    """Run Presidio (EN) for patterns; optionally include EN NER."""
    try:
        analyzer = _pattern_analyzer(config)
    except RuntimeError as exc:
        logger.warning("%s", exc)
        # Still run custom pattern recognizers standalone
        return _standalone_pattern_recognizers(
            text, entities, config=config, nlp_passes=nlp_passes
        )

    if include_ner:
        ent_list = list(entities)
    else:
        # Pattern / structured only — do NOT run Presidio's English SpacyRecognizer
        # for PERSON/ORG/LOCATION (it mis-tags Finnish form labels like
        # "Rekisterinumero"). Those come from language-specific spaCy passes +
        # our street/company/brand heuristics.
        ner_types = {"PERSON", "ORG", "LOCATION", "NRP", "DATE_TIME"}
        ent_list = [e for e in entities if e not in ner_types]
        if not ent_list:
            return _standalone_pattern_recognizers(
                text, entities, config=config, nlp_passes=nlp_passes
            )

    # Pull phones slightly below the default threshold so unlabeled
    # international numbers are not dropped; non-phone types are re-filtered.
    analyze_threshold = score_threshold
    if "PHONE_NUMBER" in ent_list:
        analyze_threshold = min(score_threshold, _PHONE_LOW_CONFIDENCE_FLOOR)

    try:
        found = analyzer.analyze(
            text=text,
            language="en",
            entities=ent_list,
            score_threshold=analyze_threshold,
        )
    except Exception as exc:
        logger.warning("Presidio pattern analyze failed: %s", exc)
        found = []

    found = [r for r in found if _keep_pattern_result(r, text, score_threshold)]

    # Always run custom patterns (FI IDs, plates, URLs, streets, company suffixes)
    found.extend(
        _standalone_pattern_recognizers(
            text, entities, config=config, nlp_passes=nlp_passes
        )
    )
    return found


def _standalone_pattern_recognizers(
    text: str,
    entities: list[str],
    *,
    config: AnonymizerConfig | None = None,
    nlp_passes: list[str] | None = None,
) -> list[RecognizerResult]:
    """Custom regex/suffix recognizers that must run for every document."""
    results: list[RecognizerResult] = []
    passes = {p.casefold() for p in (nlp_passes or [])}
    # FI plates when Finnish pass (or unknown lang — keep FI for safety).
    # Broader EU/US plates only when English pass is explicit.
    run_fi_plate = (not passes) or ("fi" in passes)
    run_license_plate = "en" in passes

    # Built-in class specs: (class, entity codes they may emit)
    specs: list[tuple[type, list[str]]] = [
        (FiHetuRecognizer, ["FI_HETU"]),
        (FiBusinessIdRecognizer, ["FI_BUSINESS_ID"]),
        (FiVatRecognizer, ["FI_VAT"]),
        (FiPhoneRecognizer, ["PHONE_NUMBER"]),
        (FiPostalCodeRecognizer, ["FI_POSTAL_CODE"]),
        (WebUrlRecognizer, ["URL"]),
        (VehicleVinRecognizer, ["VEHICLE_VIN"]),
        (
            StreetRecognizer,
            ["STREET", "CITY", "FI_POSTAL_CODE", "LOCATION"],
        ),
        (CompanyRecognizer, ["ORG"]),
        (BrandOrgRecognizer, ["ORG"]),
        (PersonNameRecognizer, ["PERSON"]),
    ]
    if run_fi_plate:
        specs.insert(4, (FiPlateRecognizer, ["FI_LICENSE_PLATE"]))
    if run_license_plate:
        # After FI plate so merge can prefer FI_LICENSE_PLATE on overlap
        insert_at = 5 if run_fi_plate else 4
        specs.insert(insert_at, (LicensePlateRecognizer, ["LICENSE_PLATE"]))

    for Rec, ents in specs:
        if entities and not any(e in entities for e in ents):
            continue
        # Pass full entity filter so StreetRecognizer can emit STREET/CITY/POSTAL
        results.extend(Rec().analyze(text, entities=entities or ents))

    # Config plugins (YAML patterns / Python EntityRecognizer instances)
    if config is not None:
        for rec in config.plugin_recognizers:
            rec_ents = list(getattr(rec, "supported_entities", None) or [])
            if entities and rec_ents and not any(e in entities for e in rec_ents):
                continue
            try:
                results.extend(rec.analyze(text, entities=entities or rec_ents))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Plugin recognizer %s failed: %s", getattr(rec, "name", rec), exc)
    return results


# Structured address types beat residual LOCATION on ties (fallback if no registry)
_ENTITY_PRIORITY = {
    "STREET": 3,
    "CITY": 3,
    "FI_POSTAL_CODE": 3,
    "FI_LICENSE_PLATE": 4,  # Prefer over generic LICENSE_PLATE on overlap
    "LICENSE_PLATE": 3,
    "FI_HETU": 3,
    "FI_BUSINESS_ID": 3,
    "FI_VAT": 3,
    "EMAIL_ADDRESS": 3,
    "PHONE_NUMBER": 3,
    "URL": 3,
    "IBAN_CODE": 3,
    "VEHICLE_VIN": 3,
    "PERSON": 2,
    "ORG": 2,
    "LOCATION": 1,
}


def _type_priority(
    entity_type: str, registry: EntityTypeRegistry | None = None
) -> int:
    if registry is not None:
        return registry.priority_for(entity_type, default=_ENTITY_PRIORITY.get(entity_type, 0))
    return _ENTITY_PRIORITY.get(entity_type, 0)


def _merge_results(
    results: list[RecognizerResult],
    registry: EntityTypeRegistry | None = None,
) -> list[RecognizerResult]:
    """Resolve overlapping spans: higher score, then type priority, then longer."""
    if not results:
        return []

    def sort_key(r: RecognizerResult):
        return (
            r.start,
            -(r.end - r.start),
            -r.score,
            -_type_priority(r.entity_type, registry),
        )

    ordered = sorted(results, key=sort_key)
    merged: list[RecognizerResult] = []
    for r in ordered:
        conflict = False
        for i, existing in enumerate(merged):
            if r.start < existing.end and r.end > existing.start:
                conflict = True
                r_len = r.end - r.start
                e_len = existing.end - existing.start
                r_pri = _type_priority(r.entity_type, registry)
                e_pri = _type_priority(existing.entity_type, registry)
                replace = False
                if r.score > existing.score:
                    replace = True
                elif r.score == existing.score:
                    if r_pri > e_pri:
                        replace = True
                    elif r_pri == e_pri and r_len > e_len:
                        replace = True
                elif r_pri > e_pri and r.score >= existing.score - 0.15:
                    # Structured STREET/CITY/POSTAL over slightly higher LOCATION
                    replace = True
                if replace:
                    merged[i] = r
                break
        if not conflict:
            merged.append(r)
    return sorted(merged, key=lambda r: r.start)


def _denylist_hits(
    text: str,
    denylist: Iterable,
    entities: set[str],
) -> list[RecognizerResult]:
    results: list[RecognizerResult] = []
    lower = text.casefold()
    for entry in denylist:
        needle = entry.text.strip()
        if not needle:
            continue
        etype = entry.entity_type.upper()
        start = 0
        nlow = needle.casefold()
        while True:
            idx = lower.find(nlow, start)
            if idx < 0:
                break
            rr = RecognizerResult(
                entity_type=etype,
                start=idx,
                end=idx + len(needle),
                score=1.0,
            )
            from anonymizer.anonymize.ner_meta import set_source

            set_source(rr, "denylist")
            results.append(rr)
            start = idx + max(len(needle), 1)
    return results


# Possessive / role prefixes common on FI forms ("Yrityksen Y-tunnus")
_FI_LABEL_PREFIX = re.compile(
    r"(?i)^(yrityksen|asiakkaan|henkilön|työntekijän|myyjän|ostajan|"
    r"toimittajan|tilaajan|vakuutuksenottajan|vakuutuksenantajan|"
    r"vuokralaisen|vuokranantajan)\s+"
)

# Value-looking remainder after a label in two-column layouts
_LABEL_VALUE_REST = re.compile(
    r"\s+(?:"
    r"\d[\d\s\-./]{2,}|"  # Y-tunnus / phone / postcode-ish
    r"FI\d{8}|"  # FI VAT
    r"[A-ZÅÄÖ]{2,3}-\d{1,4}|"  # plate-like
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+|"  # email
    r"\+?\d[\d\s\-()]{5,}"  # phone
    r")"
)


def _allowlist_filter(
    text: str,
    results: list[RecognizerResult],
    allowlist: list[str],
) -> list[RecognizerResult]:
    if not allowlist:
        return results
    allowed = {normalize_entity_text(a) for a in allowlist if a}
    # Longer allow entries first for suffix checks
    allowed_sorted = sorted((a for a in allowed if a), key=len, reverse=True)
    label_types = {"ORG", "PERSON", "LOCATION", "STREET", "CITY"}

    kept: list[RecognizerResult] = []
    for r in results:
        surface_n = normalize_entity_text(text[r.start : r.end])
        if surface_n in allowed:
            continue
        if r.entity_type in label_types and _allowlist_label_phrase(
            surface_n, allowed_sorted
        ):
            continue
        kept.append(r)
    return kept


def _allowlist_label_phrase(surface_n: str, allowed_sorted: list[str]) -> bool:
    """True when surface is an allowlisted label or possessive + allowlisted label.

    Exact allowlist is handled by the caller. This covers
    ``yrityksen y-tunnus`` when ``y-tunnus`` is allowlisted, without bare
    substring matches inside arbitrary company names.
    """
    if not surface_n or not allowed_sorted:
        return False
    for a in allowed_sorted:
        if surface_n == a:
            return True
        # Possessive / role prefix + exact allowlisted label
        if surface_n.endswith(a) and len(surface_n) > len(a):
            head = surface_n[: -len(a)].rstrip()
            if _FI_LABEL_PREFIX.match(head + " "):
                return True
            # Also: surface ends with allowlisted multi-word label after one token
            # e.g. "company business id" when "business id" allowed — skip unless
            # FI prefix (EN handled via expanded template phrases).
    return False


# Morphological cue for form-field labels (not a place/person catalog)
_LABEL_TAIL = re.compile(
    r"(?i)(numero|tunniste|tunnus|osoite|koodi|kenttä|field|label|code|"
    r"email|e-mail|phone|mobile|name|nimi|iban|bic)$"
)


_LEGAL_FORM_TOKEN = re.compile(
    r"(?i)\b(oyj|oy|abp|ab|ky|ltd|limited|inc|corp|llc|llp|plc|gmbh)\b"
)


def _looks_like_field_label(text: str, start: int, end: int) -> bool:
    """True for form labels such as 'Rekisterinumero/tunniste:' or 'Osoite:'.

    Heuristic only — does not drop real names/companies that happen to sit
    before a colon (e.g. signature lines 'NORDIC WIDGETS OY: ____').
    Also catches two-column layouts: ``Yrityksen Y-tunnus    1234567-8``.
    """
    surface = text[start:end].strip()
    if not surface or len(surface) > 80:
        return False
    # Companies with legal forms are never treated as field labels
    if _LEGAL_FORM_TOKEN.search(surface):
        return False
    rest = text[end : end + 48]
    followed_by_sep = bool(re.match(r"\s*[/：:]", rest)) or surface.endswith(":")
    followed_by_value = bool(_LABEL_VALUE_REST.match(rest))
    # "Rekisterinumero/tunniste" style
    if "/" in surface and _LABEL_TAIL.search(surface.split("/")[-1].strip()):
        return True
    # Label morphology + separator or column value
    if _LABEL_TAIL.search(surface) and (
        followed_by_sep
        or followed_by_value
        or re.match(r"\s*(\n|$)", rest)
    ):
        return True
    # FI possessive field: "Yrityksen Y-tunnus" / "Asiakkaan nimi"
    if _FI_LABEL_PREFIX.match(surface) and _LABEL_TAIL.search(surface):
        return True
    # Single-token label before colon/slash: "Osoite:"
    if followed_by_sep and len(surface.split()) == 1:
        return True
    return False


def _filter_field_labels(
    text: str, results: list[RecognizerResult]
) -> list[RecognizerResult]:
    """Drop LOCATION/ORG/PERSON hits that are clearly form field labels."""
    kept: list[RecognizerResult] = []
    for r in results:
        if r.entity_type in {
            "LOCATION",
            "STREET",
            "CITY",
            "ORG",
            "PERSON",
        } and _looks_like_field_label(text, r.start, r.end):
            continue
        kept.append(r)
    return kept


def _drop_noisy_surfaces(
    text: str, results: list[RecognizerResult]
) -> list[RecognizerResult]:
    """Drop spans that cross newlines or are empty after strip (parse noise)."""
    kept: list[RecognizerResult] = []
    for r in results:
        if r.end <= r.start or r.start < 0 or r.end > len(text):
            continue
        surface = text[r.start : r.end]
        if "\n" in surface or "\r" in surface:
            continue
        if not surface.strip():
            continue
        kept.append(r)
    return kept


def _filter_false_org_location(
    text: str, results: list[RecognizerResult]
) -> list[RecognizerResult]:
    """Backward-compatible alias for unified post-merge FP filter."""
    return _filter_entity_false_positives(text, results)


def _has_legal_form(surface: str) -> bool:
    return bool(_LEGAL_FORM_RE.search(surface))


def _boilerplate_neighbourhood(
    text: str,
    start: int,
    end: int,
    lexicon: LexiconView,
) -> bool:
    """True if span sits next to legal section cues (§, clause, liite, …)."""
    left = text[max(0, start - _BOILERPLATE_WINDOW) : start]
    right = text[end : min(len(text), end + _BOILERPLATE_WINDOW)]
    window = f"{left} {right}".casefold()
    if "§" in left or "§" in right:
        return True
    # Word-ish tokens in the window
    for raw in re.findall(r"[\wÅÄÖåäö-]+", window, flags=re.UNICODE):
        t = raw.casefold().strip("-")
        if t in lexicon.boilerplate_cues:
            return True
    return False


# Finnish street-name endings — single-token PERSON with these suffixes is a stem FP
_FI_STREET_STEM_RE = re.compile(
    r"(?i)^[\wÅÄÖåäö\-]+(?:katu|tie|kuja|polku|väylä|raitti|tori|aukio|"
    r"puistikko|ranta|mäki|rinne|bulevardi|esplanadi|puisto|kaari|penger|"
    r"silta|laituri|kallio|niemi|saari|kylä|kierto)$"
)

# ALL-CAPS Western/Finnish given+family name stacks (eIDAS / FTN signature pages)
_ALL_CAPS_NAME_TOKEN = re.compile(r"^[A-ZÅÄÖ]{2,}(?:-[A-ZÅÄÖ]+)?$")
_SIGNATURE_CUE_RE = re.compile(
    r"(?i)\b(ftn|identification|signers?|signature|allekirjoit|name\s+date|"
    r"credit\s+leasing|pades|eidas)\b"
)


def _looks_like_all_caps_person_name(surface: str) -> bool:
    toks = [t for t in surface.split() if t.strip(".,;:'\"")]
    if not (2 <= len(toks) <= 4):
        return False
    if _has_legal_form(surface):
        return False
    return all(_ALL_CAPS_NAME_TOKEN.fullmatch(t) for t in toks)


def _retag_all_caps_org_names_to_person(
    text: str, results: list[RecognizerResult]
) -> list[RecognizerResult]:
    """Prefer PERSON for ALL-CAPS multi-token name stacks mis-tagged as ORG."""
    out: list[RecognizerResult] = []
    for r in results:
        if r.entity_type != "ORG":
            out.append(r)
            continue
        surface = text[r.start : r.end]
        if not _looks_like_all_caps_person_name(surface):
            out.append(r)
            continue
        # BEST-CARAVAN OY / legal forms already excluded by _looks_like_all_caps_person_name
        out.append(
            RecognizerResult(
                entity_type="PERSON",
                start=r.start,
                end=r.end,
                score=max(r.score, 0.8),
            )
        )
    return out


def _street_name_stems(text: str, results: list[RecognizerResult]) -> set[str]:
    """Street name tokens from STREET hits (text before the house number)."""
    stems: set[str] = set()
    for r in results:
        if r.entity_type != "STREET":
            continue
        surface = text[r.start : r.end].strip()
        # "Examplepolku 1 A 2" → Examplepolku; "Testitie 18" → Testitie
        m = re.match(
            r"^([\wÅÄÖåäö\-]+(?:\s+[\wÅÄÖåäö\-]+)?)"
            r"(?=\s+\d)",
            surface,
            flags=re.UNICODE,
        )
        if m:
            stems.add(m.group(1).casefold())
        else:
            stems.add(surface.casefold())
    return stems


def _filter_entity_false_positives(
    text: str,
    results: list[RecognizerResult],
    lexicon: LexiconView | None = None,
) -> list[RecognizerResult]:
    """Drop role/legal boilerplate ORG, false PERSON, commercial LOCATION.

    Applied after merge and after org-stem expansion so BrandOrg / Company /
    stem hits get the same discipline as spaCy-time gates.
    """
    lex = lexicon or builtin_lexicon()
    street_stems = _street_name_stems(text, results)
    kept: list[RecognizerResult] = []
    for r in results:
        surface = text[r.start : r.end]
        if r.entity_type == "ORG":
            if is_contract_role_surface(surface, lex):
                continue
            if is_legal_phrase_surface(surface, lex):
                continue
            if _is_all_caps_section_header(surface):
                continue
            # English signing/eIDAS chrome
            if re.search(
                r"(?i)^(front\s+page|the\s+electronic\s+signatures|"
                r"eu-compliant\s+pades|advanced\s+electronic\s+signatures)$",
                surface.strip(),
            ):
                continue
            # Word TOC / field errors
            if re.search(r"(?i)error!\s*bookmark\s+not\s+defined", surface):
                continue
            # Job titles / consulting roles / SaaS tool labels (not companies)
            if _looks_like_job_title_or_tool(surface) and not _has_legal_form(surface):
                continue
            if not _has_legal_form(surface) and re.search(
                r"(?i)\b(leasingkohde|sopimusehdot|peruutusehdot|yleiset\s+ehdot|"
                r"yleiset\s+sopimusehdot|vastuunrajoitus|salassapito|"
                r"myyjäliike)\b",
                surface,
            ):
                continue
            # "Jos Asiakas" / "Lisäksi Asiakas" boilerplate
            if re.search(r"(?i)^(jos|lisäksi)\s+asiakas\b", surface.strip()):
                continue
            # Multi-token ORG with no legal form and only domain noise tokens
            if not _has_legal_form(surface):
                toks = [t for t in surface.split() if t.strip(".,;:'\"")]
                if len(toks) >= 2 and tokens_all_domain_noise(toks, lex):
                    continue
                # Single-token: weak stem / commercial compound / role
                if len(toks) == 1:
                    if _COMMERCIAL_LOC_SUFFIX.search(toks[0]):
                        continue
                    if is_weak_org_stem(toks[0], lex) and len(toks[0]) <= 24:
                        continue
                # Domain-noise surface next to § / clause / liite → boilerplate
                if tokens_all_domain_noise(toks, lex) and _boilerplate_neighbourhood(
                    text, r.start, r.end, lex
                ):
                    continue
                if (
                    len(toks) <= 3
                    and not _has_legal_form(surface)
                    and _boilerplate_neighbourhood(text, r.start, r.end, lex)
                    and tokens_all_domain_noise(toks, lex)
                ):
                    continue
        if r.entity_type == "PERSON":
            if is_contract_role_surface(surface, lex) or is_legal_phrase_surface(
                surface, lex
            ):
                continue
            if _looks_like_job_title_or_tool(surface):
                continue
            # Inflected insurer / role mash ("LähiTapiolaan, Myyjään")
            if re.search(
                r"(?i)\b(myyjä\w*|asiakas\w*|lähitapiola\w*)\b",
                surface,
            ) and (
                "," in surface
                or re.search(r"(?i)lähitapiola\w+", surface)
            ):
                # Keep real people like "Myyjäinen" rare; require insurer or dual role
                if re.search(r"(?i)lähitapiola", surface) or (
                    re.search(r"(?i)myyjä", surface)
                    and re.search(r"(?i)asiakas|lähi", surface)
                ):
                    continue
            toks = [t for t in surface.split() if t.strip(".,;:'\"")]
            if len(toks) >= 2 and tokens_all_domain_noise(toks, lex):
                continue
            if surface == surface.casefold():
                continue
            # Street stem mis-tagged as PERSON ("Examplepolku", "Testikatu")
            if surface.casefold() in street_stems or _FI_STREET_STEM_RE.match(
                surface.strip()
            ):
                continue
            # Single-token Title Case role / legalish label ("Broker", "Publisher")
            if len(toks) == 1:
                t0 = toks[0]
                low = t0.casefold()
                if is_contract_role_surface(t0, lex) or is_legal_phrase_surface(t0, lex):
                    continue
                if low in (
                    lex.legalish_tokens | lex.formish_tokens | lex.doc_title_tails
                ):
                    continue
                # Bare seniority / ticket labels
                if low in {
                    "junior",
                    "senior",
                    "lead",
                    "principal",
                    "epic",
                    "id",
                }:
                    continue
            if re.fullmatch(r"(?i)epic\s*id", surface.strip()):
                continue
            if (
                len(toks) <= 3
                and tokens_all_domain_noise(toks, lex)
                and _boilerplate_neighbourhood(text, r.start, r.end, lex)
            ):
                continue
        if r.entity_type == "STREET" and not re.search(r"\d", surface):
            # Morphology-only false streets (Jira-seuranta, Jälkiseuranta)
            continue
        if r.entity_type in {"LOCATION", "CITY"} and _looks_like_false_location(
            surface, lex
        ):
            continue
        # Soft-hyphen / mid-word wrap LOCATION garbage (työhyvinvoin-nista, ta-solla)
        if r.entity_type == "LOCATION" and (
            "\u00ad" in surface
            or re.search(r"[A-Za-zÅÄÖåäö]{2}-[a-zåäö]{2,}", surface)
            or re.fullmatch(r"[A-Z]{2,4}", surface.strip())  # SDM, QA-ish tags
        ):
            continue
        kept.append(r)
    return kept


def _looks_like_job_title_or_tool(surface: str) -> bool:
    """True for consulting role titles and common SaaS/tool labels (not legal-form ORGs)."""
    s = surface.strip().strip(".,;:–-")
    if not s:
        return False
    low = s.casefold()
    # Productivity / ticket tools (not customer PII)
    if low in {
        "teams",
        "team",
        "salesforce",
        "salesforcen",
        "sharepoint",
        "jira",
        "excel",
        "retro",
        "retainer",
        "presales",
        "pre-sales",
        "sales",
        "secman",
        "lead",
        "leadin",
        "liidin",
        "leadiä",
        "team lead",
        "team leadin",
        "team leadit",
    }:
        return True
    if re.fullmatch(r"(?i)jira(\s+)?(epic\s+)?id", s):
        return True
    # Consulting / delivery role titles (EN + FI), optional Finnish case endings
    if re.search(
        r"(?i)^(?:"
        r"(?:junior|senior|lead|principal|presales|pre[\s\-]?sales)\s+)?"
        r"(?:consultant|consultants|consulting(?:\s+lead|\s+manager)?|"
        r"team\s+leads?|principal(?:\s+consulting)?(?:\s+lead)?|"
        r"service\s+area\s+owners?|vastuukonsultti|"
        r"presales\s+consultant|delivery\s+consulting|"
        r"consulting\s+manager(?:ille|lla|lta|n)?|consultin'?s?\s+manager(?:ille|lla|lta|n)?|"
        r"dfir\s+lead|offensive\s+lead|ot\s+lead|"
        r"qa\s+principal\s+lead|managing\s+director|"
        r"toimitusjohtaja|myyntipäällikkö|vastuukonsultti)"
        r"(?:lle|lla|lta|n|ä|a|in|it)?"
        r"(?:\s*[–\-].*)?$",
        s,
    ):
        return True
    # Inflected / phrasal role fragments without a Given+Family person shape
    if re.search(
        r"(?i)("
        r"team\s+lead|principalille|consulting\s+managerille|"
        r"service\s+area\s+ownerille|vastuukonsultti|"
        r"presales|pre[\s\-]?sales|resursointi\s+principal|"
        r"ilmoitus\s+principalille|rooli\s+henkilö|"
        r"lead\s+vastaa|lead\s+service|ot\s+lead|"
        r"pre[\s\-]?sales\s+consultant|vastuukonsultti\s+\w+"
        r")",
        s,
    ):
        return True
    # Role phrase (+ optional single given name) without legal form → not an ORG
    if re.search(
        r"(?i)\b(lead|manager|owner|konsultti|principal|consultant|vastuukonsultti)\b",
        s,
    ) and not _has_legal_form(s):
        role_toks = {
            "lead",
            "manager",
            "owner",
            "consultant",
            "consulting",
            "principal",
            "sales",
            "qa",
            "ot",
            "dfir",
            "service",
            "area",
            "team",
            "vastuu",
            "konsultti",
            "vastuukonsultti",
            "presales",
            "pre-sales",
            "junior",
            "senior",
            "rooli",
            "henkilö",
            "lisätiedot",
            "ilmoitus",
            "resursointi",
            "vastaa",
            "viestii",
            "palvelun",
            "työkalu",
            "lisähuomio",
            "nimi",
        }

        def _stem(tok: str) -> str:
            t = tok.casefold()
            for suf in ("ille", "illa", "ilta", "lle", "lla", "lta", "ssa", "sta", "n"):
                if t.endswith(suf) and len(t) > len(suf) + 2:
                    return t[: -len(suf)]
            return t

        name_like = [
            t
            for t in re.findall(r"\b[A-ZÅÄÖ][A-Za-zÅÄÖåäö\-]{2,}\b", s)
            if _stem(t) not in role_toks
            and t.casefold() not in role_toks
            and not any(_stem(t).startswith(r) for r in role_toks if len(r) > 4)
        ]
        if len(name_like) <= 1:
            return True
    return False


def _block_ranges(blocks: list[str], sep: str = "\n\n") -> list[tuple[int, int]]:
    """Character ranges of each block inside ``sep.join(blocks)``."""
    ranges: list[tuple[int, int]] = []
    pos = 0
    for i, block in enumerate(blocks):
        if i:
            pos += len(sep)
        start = pos
        pos += len(block)
        ranges.append((start, pos))
    return ranges


def _project_results_to_block(
    results: list[RecognizerResult],
    block_start: int,
    block_end: int,
) -> list[RecognizerResult]:
    """Map document-level spans into one block's local coordinates.

    Overlapping entities are clipped to the block. Spans that only touch the
    block via a multi-block join are still applied on the overlapping slice
    (e.g. postcode+city line of a split Finnish address form).
    """
    from anonymizer.anonymize.ner_meta import copy_result

    local: list[RecognizerResult] = []
    for r in results:
        if r.end <= block_start or r.start >= block_end:
            continue
        ov_start = max(r.start, block_start)
        ov_end = min(r.end, block_end)
        loc_start = ov_start - block_start
        loc_end = ov_end - block_start
        if loc_end <= loc_start:
            continue
        local.append(copy_result(r, start=loc_start, end=loc_end))
    return local


# Sources that may turn a surviving GLiNER span into an auto-redaction.
# Neural layers (spaCy, LLM, GLiNER, FinBERT) must not corroborate each other.
_GLINER_CORROBORATORS = frozenset(
    {
        "pattern",
        "denylist",
        "org_stem",
        "person-name",
        "person_name",
        "person_alias",
    }
)
_GLINER_AGREE_FLOOR = 0.55


def _source_family(source: str) -> str:
    return (source or "").split(":", 1)[0].casefold()


def _mark_gliner_agreement(text: str, results: list[RecognizerResult]) -> None:
    """Stamp spaCy soft hits that a same-type GLiNER span supports.

    Merge drops the lower score, and GLiNER is capped below spaCy, so the
    agreement has to be recorded on the spaCy result before that merge.
    """
    from anonymizer.anonymize.ner_meta import (
        META_GLINER_AGREE,
        META_GLINER_RAW,
        SPACY_SOFT_TYPES,
        get_meta,
        get_source,
        is_soft_ner_source,
        set_meta,
    )

    gliner_hits = [r for r in results if get_source(r) == "gliner"]
    if not gliner_hits:
        return
    for spacy_hit in results:
        if not is_soft_ner_source(spacy_hit) or spacy_hit.entity_type not in SPACY_SOFT_TYPES:
            continue
        surface_key = normalize_entity_text(text[spacy_hit.start : spacy_hit.end])
        for other in gliner_hits:
            if other.entity_type != spacy_hit.entity_type:
                continue
            raw = get_meta(other, META_GLINER_RAW)
            try:
                raw_score = float(raw if raw is not None else other.score)
            except (TypeError, ValueError):
                continue
            if raw_score < _GLINER_AGREE_FLOOR:
                continue
            same_surface = (
                normalize_entity_text(text[other.start : other.end]) == surface_key
            )
            overlaps = not (other.end <= spacy_hit.start or other.start >= spacy_hit.end)
            if overlaps or same_surface:
                set_meta(spacy_hit, **{META_GLINER_AGREE: True})
                break


def _apply_gliner_policy(
    text: str,
    results: list[RecognizerResult],
    *,
    auto_mode: str = "corroborate",
    proposal_score: float = 0.55,
) -> list[RecognizerResult]:
    """Turn surviving GLiNER hits into proposals unless policy says otherwise."""
    from anonymizer.anonymize.ner_meta import (
        META_GLINER_ALIAS,
        get_meta,
        get_source,
        set_proposal,
    )

    mode = (auto_mode or "corroborate").strip().casefold()
    if mode not in {"corroborate", "always", "never"}:
        mode = "corroborate"
    out: list[RecognizerResult] = []
    for hit in results:
        if get_source(hit) != "gliner":
            out.append(hit)
            continue
        if mode == "always":
            set_proposal(hit, False)
            out.append(hit)
            continue
        if mode == "never":
            set_proposal(hit, True)
            hit.score = min(float(hit.score), proposal_score)
            out.append(hit)
            continue
        surface_key = normalize_entity_text(text[hit.start : hit.end])
        corroborated = False
        for other in results:
            if other is hit:
                continue
            same_surface = (
                normalize_entity_text(text[other.start : other.end]) == surface_key
            )
            overlaps = not (other.end <= hit.start or other.start >= hit.end)
            if not (overlaps or same_surface):
                continue
            family = _source_family(get_source(other))
            if family not in _GLINER_CORROBORATORS:
                continue
            # An alias emitted from this GLiNER hit is not outside evidence.
            if family == "person_alias" and get_meta(other, META_GLINER_ALIAS):
                continue
            corroborated = True
            break
        if corroborated:
            set_proposal(hit, False)
        else:
            set_proposal(hit, True)
            hit.score = min(float(hit.score), proposal_score)
        out.append(hit)
    return out


def _promote_corroborated_spacy(
    text: str,
    results: list[RecognizerResult],
    *,
    auto_mode: str = "corroborated",
    proposal_score: float = 0.55,
) -> list[RecognizerResult]:
    """Mark weak spaCy soft hits as proposals unless corroborated.

    Auto-redact (not a proposal) when any of:
    - non-neural overlap / same surface (pattern, denylist, org_stem, …)
    - dual soft-NER language agreement on the surface (spaCy or FinBERT)
    - PERSON with ≥2 tokens, or PERSON with contact/label neighbor context

    ORG / LOCATION / CITY without the above stay proposals (news-model noise).
    """
    from anonymizer.anonymize.ner_meta import (
        META_GLINER_AGREE,
        META_POS,
        SPACY_SOFT_TYPES,
        get_meta,
        get_source,
        is_soft_ner_source,
        set_proposal,
    )

    if auto_mode == "always":
        return results

    spacy_langs: dict[str, set[str]] = {}
    for r in results:
        if not is_soft_ner_source(r) or r.entity_type not in SPACY_SOFT_TYPES:
            continue
        key = normalize_entity_text(text[r.start : r.end])
        src = get_source(r)
        lang = src.split(":", 1)[-1] if ":" in src else ""
        spacy_langs.setdefault(key, set()).add(lang)

    out: list[RecognizerResult] = []
    for r in results:
        if auto_mode == "never":
            if is_soft_ner_source(r) and r.entity_type in SPACY_SOFT_TYPES:
                set_proposal(r, True)
                r.score = min(float(r.score), proposal_score)
            out.append(r)
            continue

        if not is_soft_ner_source(r) or r.entity_type not in SPACY_SOFT_TYPES:
            out.append(r)
            continue

        surface = text[r.start : r.end]
        surface_key = normalize_entity_text(surface)
        langs = spacy_langs.get(surface_key) or set()
        dual_spacy = len(langs) >= 2

        corroborated = dual_spacy or bool(get_meta(r, META_GLINER_AGREE))
        if not corroborated:
            for other in results:
                if other is r:
                    continue
                same_surface = (
                    normalize_entity_text(text[other.start : other.end]) == surface_key
                )
                overlaps = not (other.end <= r.start or other.start >= r.end)
                if not (overlaps or same_surface):
                    continue
                if not is_soft_ner_source(other):
                    corroborated = True
                    break

        # PERSON: multi-token names, contact neighbors, and Voikko given names
        if not corroborated and r.entity_type == "PERSON":
            pos = list(get_meta(r, META_POS) or [])
            tokens = [t for t in surface.split() if t.strip(".,;:'\"")]
            if len(tokens) >= 2 or sum(1 for p in pos if p == "PROPN") >= 2:
                corroborated = True
            elif _person_context_ok(text, r.start, r.end):
                corroborated = True
            elif _finnish_given_name_hit(r, surface):
                corroborated = True

        if corroborated:
            set_proposal(r, False)
            out.append(r)
        else:
            set_proposal(r, True)
            r.score = min(float(r.score), proposal_score)
            out.append(r)
    return out


def _alias_surface_copy(entity_map: EntityMap) -> dict[str, list[str]]:
    return {
        placeholder: list(clears)
        for placeholder, clears in entity_map.extra_clears.items()
    }


def _alias_surfaces_for_result(
    entity_map: EntityMap,
    proposal_casings: dict[str, list[str]] | None = None,
) -> dict[str, list[str]]:
    """Alias surfaces published on the result.

    Casings that belong only to a proposal are included under that proposal
    placeholder. They are omitted when the placeholder is still a live
    automatic finding, so a soft hit cannot extend an entity the sweep
    already accepted.
    """
    published = _alias_surface_copy(entity_map)
    for placeholder, clears in (proposal_casings or {}).items():
        if placeholder in entity_map.reverse:
            continue
        bucket = published.setdefault(placeholder, [])
        for clear in clears:
            if clear and clear not in bucket:
                bucket.append(clear)
    return published


def _remember_proposal_casing(
    casings: dict[str, list[str]],
    placeholder: str,
    canonical: str,
    surface: str,
) -> None:
    """Keep a later exact casing of a proposal that is not in the live map."""
    variant = (surface or "").strip()
    if not variant or variant == (canonical or "").strip():
        return
    bucket = casings.setdefault(placeholder, [])
    if variant not in bucket:
        bucket.append(variant)


def _redaction_span(
    entity_map: EntityMap,
    hit: EntityHit,
    block_index: int,
) -> tuple[int, int, int, str, str] | None:
    """One engine replacement, or None when the hit never joined the live map."""
    placeholder = entity_map.lookup(hit.entity_type, hit.text)
    if not placeholder or placeholder not in entity_map.reverse:
        return None
    return (block_index, hit.start, hit.end, placeholder, hit.text)


def _bind_document_aliases(
    text: str,
    auto_results: list[RecognizerResult],
    entity_map: EntityMap,
    langs: list[str] | tuple[str, ...] | None,
) -> None:
    """Point inflected company and person surfaces at one placeholder each."""
    from anonymizer.anonymize.person_aliases import person_alias_bindings

    for binding in find_org_alias_bindings(text, auto_results):
        if binding.primary and binding.alias:
            entity_map.bind_equivalent("ORG", binding.primary, [binding.alias])
    for binding in person_alias_bindings(text, auto_results, langs=langs):
        if binding.primary:
            entity_map.bind_equivalent("PERSON", binding.primary, binding.aliases)


def _finnish_given_name_hit(result: RecognizerResult, surface: str) -> bool:
    """True when Voikko reads this single token as a Finnish given name."""
    from anonymizer.anonymize.ner_meta import META_VOIKKO_ETUNIMI, get_meta, get_source
    from anonymizer.anonymize.voikko_fi import is_finnish_given_name

    if get_meta(result, META_VOIKKO_ETUNIMI) is True:
        return True
    source = get_source(result)
    if not source.endswith(":fi"):
        return False
    tokens = [tok for tok in surface.split() if tok.strip(".,;:'\"")]
    if len(tokens) != 1:
        return False
    return is_finnish_given_name(surface) is True


def _split_auto_and_proposals(
    results: list[RecognizerResult],
) -> tuple[list[RecognizerResult], list[RecognizerResult]]:
    from anonymizer.anonymize.ner_meta import is_proposal

    auto: list[RecognizerResult] = []
    proposals: list[RecognizerResult] = []
    for r in results:
        if is_proposal(r):
            proposals.append(r)
        else:
            auto.append(r)
    return auto, proposals


def _assign_proposal_placeholders(
    proposal_results: list[RecognizerResult],
    text: str,
    entity_map: EntityMap,
    auto_placeholders: set[str],
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Reserve placeholders for spaCy proposals; leave them out of the live map.

    Casings of one proposed surface share a placeholder. Later exact casings
    are returned separately so Review can redact them when that proposal is
    enabled. A casing of an entity the automatic sweep already owns is not
    recorded and does not become its own proposal. The proposal placeholder
    is removed from the live map, so ``--no-review`` does not redact it.
    """
    proposals: dict[str, str] = {}
    casings: dict[str, list[str]] = {}
    # Survives detachment. The live forward key is popped so a soft hit
    # cannot be swept, and a later casing would otherwise mint a new id.
    detached: dict[tuple[str, str], str] = {}
    for r in sorted(proposal_results, key=lambda x: (x.start, x.end)):
        surface = text[r.start : r.end]
        if not surface.strip():
            continue
        label = placeholder_label(r.entity_type, entity_map.registry)
        key = (label, normalize_entity_text(surface))
        if key in detached:
            placeholder = detached[key]
            _remember_proposal_casing(
                casings, placeholder, proposals[placeholder], surface
            )
            continue
        # Do not attach this casing to an entity the sweep already finished.
        ph = entity_map.get_or_assign(
            r.entity_type, surface, record_variant=False
        )
        if ph in auto_placeholders:
            continue
        proposals[ph] = surface
        detached[key] = ph
        # Detach so apply_known_surfaces will not redact this surface.
        entity_map.reverse.pop(ph, None)
        entity_map._forward.pop(key, None)
    return proposals, casings


def _build_hit_meta(
    mapping: dict[str, str],
    hits: list[EntityHit],
    proposal_results: list[RecognizerResult],
    text: str,
    proposals: dict[str, str],
    lang_passes: list[str],
) -> dict[str, dict]:
    from anonymizer.anonymize.ner_meta import (
        META_POS,
        META_SINGLE_TOKEN,
        META_SOURCE,
        META_SPACY_LABEL,
        get_meta,
    )

    # Prefer first hit per normalized surface
    by_surface: dict[str, EntityHit] = {}
    for h in hits:
        key = normalize_entity_text(h.text)
        if key not in by_surface:
            by_surface[key] = h

    meta: dict[str, dict] = {}
    for ph, original in mapping.items():
        h = by_surface.get(normalize_entity_text(original))
        if h:
            meta[ph] = {
                "entity_type": h.entity_type,
                "source": h.source,
                "sources": [h.source] if h.source else [],
                "pos": list(h.pos),
                "single_token": h.single_token,
                "spacy_label": h.spacy_label,
                "lang_passes": list(lang_passes),
            }

    for r in proposal_results:
        surface = text[r.start : r.end]
        key = normalize_entity_text(surface)
        ph = next(
            (
                p
                for p, orig in proposals.items()
                if normalize_entity_text(orig) == key
            ),
            None,
        )
        if not ph:
            continue
        src = str(get_meta(r, META_SOURCE) or "")
        meta[ph] = {
            "entity_type": r.entity_type,
            "source": src,
            "sources": [src] if src else [],
            "pos": list(get_meta(r, META_POS) or []),
            "single_token": bool(get_meta(r, META_SINGLE_TOKEN)),
            "spacy_label": str(get_meta(r, META_SPACY_LABEL) or ""),
            "lang_passes": list(lang_passes),
        }
    return meta


def apply_stable_placeholders(
    text: str,
    results: list[RecognizerResult],
    entity_map: EntityMap | None = None,
    *,
    style: str = "placeholder",
) -> tuple[str, EntityMap, list[EntityHit]]:
    """Replace spans with stable placeholders or delete them.

    ``style``:
      - ``placeholder`` (default): insert ``[TYPE_n]`` tags
      - ``remove``: delete the span (empty replacement)

    Map keys remain placeholder tags either way (for ``--map`` / counts).
    Indices follow first appearance (left-to-right); mutation is applied
    right-to-left so character offsets remain valid.
    """
    from anonymizer.anonymize.config import normalize_redact_style

    style = normalize_redact_style(style)
    if entity_map is None:
        entity_map = EntityMap()
    forward = sorted(results, key=lambda r: (r.start, r.end))
    planned: list[tuple[RecognizerResult, str, str]] = []
    hits: list[EntityHit] = []
    from anonymizer.anonymize.ner_meta import (
        META_POS,
        META_SINGLE_TOKEN,
        META_SOURCE,
        META_SPACY_LABEL,
        get_meta,
        is_proposal,
    )

    for r in forward:
        surface = text[r.start : r.end]
        placeholder = entity_map.get_or_assign(r.entity_type, surface)
        planned.append((r, surface, placeholder))
        pos = list(get_meta(r, META_POS) or [])
        hits.append(
            EntityHit(
                entity_type=r.entity_type,
                text=surface,
                start=r.start,
                end=r.end,
                score=r.score,
                source=str(get_meta(r, META_SOURCE) or ""),
                pos=pos,
                single_token=bool(get_meta(r, META_SINGLE_TOKEN)),
                spacy_label=str(get_meta(r, META_SPACY_LABEL) or ""),
                proposal=is_proposal(r),
            )
        )
    chars = list(text)
    for r, _surface, placeholder in sorted(
        planned, key=lambda item: item[0].start, reverse=True
    ):
        replacement = "" if style == "remove" else placeholder
        chars[r.start : r.end] = list(replacement)
    out = "".join(chars)
    if style == "remove":
        # Collapse runs of spaces/tabs left by deletions (keep newlines).
        out = re.sub(r"[^\S\n]{2,}", " ", out)
    return out, entity_map, hits


def _surface_search_forms(original: str) -> list[str]:
    """Exact + NBSP variants of a mapped cleartext surface."""
    forms: list[str] = []
    seen: set[str] = set()

    def add(s: str) -> None:
        if s and s not in seen:
            seen.add(s)
            forms.append(s)

    add(original)
    if "\u00a0" in original:
        add(original.replace("\u00a0", " "))
    if " " in original:
        add(original.replace(" ", "\u00a0"))
    return forms


def _flexible_token_pattern(original: str) -> re.Pattern[str] | None:
    """Regex allowing flexible whitespace/newlines between tokens of *original*."""
    tokens = [t for t in re.split(r"\s+", original.strip()) if t]
    if len(tokens) < 2:
        return None
    if any(len(t) < 2 for t in tokens):
        return None
    parts = [re.escape(t) for t in tokens]
    # Spaces, NBSP, or one/two newlines between name tokens (signature wraps)
    gap = r"(?:[ \t\u00a0]+|\n\n?)"
    return re.compile(gap.join(parts))


def apply_known_surfaces(
    text: str,
    entity_map: EntityMap,
    *,
    style: str = "placeholder",
) -> str:
    """Replace any remaining mapped cleartext using the document-wide map.

    NER often tags only the first occurrence of a repeated signer name; later
    signature pages still contain the same surface. After span projection,
    sweep known ``entity_map.reverse`` originals (longest first) so placeholders
    stay stable across the whole document.

    Also handles:
    - NBSP↔space variants (postal+city lines)
    - Multi-token surfaces split across newlines (``FIRST\\nLAST``)
    - Orphan ALL-CAPS last-name lines matching a mapped multi-token surface
    """
    from anonymizer.anonymize.config import normalize_redact_style

    style = normalize_redact_style(style)
    if not text or not entity_map.reverse:
        return text
    # Longest cleartext first so multi-word names beat substrings.
    # Alias surfaces (inflected forms) share the canonical placeholder.
    combined: list[tuple[str, str]] = [
        (placeholder, original)
        for placeholder, original in entity_map.reverse.items()
        if original
    ]
    for placeholder, clears in entity_map.extra_clears.items():
        if placeholder not in entity_map.reverse:
            continue
        for clear in clears:
            if clear:
                combined.append((placeholder, clear))
    combined.sort(key=lambda kv: (-len(kv[1]), kv[0]))
    items = sorted(
        ((placeholder, original) for placeholder, original in entity_map.reverse.items()),
        key=lambda kv: (-len(kv[1]), kv[0]),
    )
    from anonymizer.anonymize.surfaces import (
        replace_surface_form,
        span_matches_surface_edges,
    )

    out = text
    for placeholder, original in combined:
        if not original:
            continue
        replacement = "" if style == "remove" else placeholder
        for form in _surface_search_forms(original):
            out = replace_surface_form(out, form, replacement)
        flex = _flexible_token_pattern(original)
        if flex is not None and flex.search(out):
            edge_form = original.strip()

            def _flex_repl(
                match: re.Match[str],
                source: str = out,
                form: str = edge_form,
                repl: str = replacement,
            ) -> str:
                if span_matches_surface_edges(
                    source, match.start(), match.end(), form
                ):
                    return repl
                return match.group(0)

            out = flex.sub(_flex_repl, out)

    # Orphan surname line: sole ALL-CAPS token equals last token of a mapped name
    orphan_lines = re.compile(
        r"(?m)^([A-ZÅÄÖ]{3,}(?:-[A-ZÅÄÖ]+)?)\s*$",
    )
    last_token_map: dict[str, str] = {}
    for placeholder, original in items:
        toks = [t for t in re.split(r"\s+", original.strip()) if t]
        if len(toks) < 2:
            continue
        last = toks[-1]
        if not re.fullmatch(r"[A-ZÅÄÖ]{3,}(?:-[A-ZÅÄÖ]+)?", last):
            continue
        # Prefer longer originals if two share a last token
        if last not in last_token_map or len(original) > len(
            entity_map.reverse.get(last_token_map[last], "")
        ):
            last_token_map[last] = placeholder

    if last_token_map:

        def _orphan_sub(m: re.Match[str]) -> str:
            tok = m.group(1)
            ph = last_token_map.get(tok)
            if not ph:
                return m.group(0)
            return "" if style == "remove" else ph

        out = orphan_lines.sub(_orphan_sub, out)

    # Remaining ALL-CAPS tokens from a mapped ALL-CAPS PERSON name
    # (e.g. ``[PERSON_4] MIDDLE`` when LAST lived in the next block).
    for placeholder, original in items:
        if not placeholder.startswith("[PERSON"):
            continue
        toks = [t for t in re.split(r"\s+", original.strip()) if t]
        if len(toks) < 2 or not all(_ALL_CAPS_NAME_TOKEN.fullmatch(t) for t in toks):
            continue
        replacement = "" if style == "remove" else placeholder
        for tok in toks:
            if len(tok) < 3:
                continue
            out = re.sub(
                rf"(?<![A-ZÅÄÖa-zåäö]){re.escape(tok)}(?![A-ZÅÄÖa-zåäö])",
                replacement,
                out,
            )

    if style == "remove":
        out = re.sub(r"[^\S\n]{2,}", " ", out)
    return out


class DocumentAnonymizer:
    """Anonymizer pipeline: patterns + heuristics + neural NER (+ optional LLM).

    Layers (no production search lists of companies/people):
      1. Structural patterns — IDs, plates, postcodes, URLs, legal-form morphology
      2. Heuristics — capitalisation, address shape, spaCy POS filters
      3. Neural NER — spaCy models for PERSON/ORG/LOCATION
      4. Optional ONNX GLiNER — person, organization, address (off by default)
      5. Optional LLM — surface extraction; may use synthetic few-shot *teaching*
         examples in the prompt (not grepped from user documents)
      6. User denylist/allowlist from config only

    Synthetic strings in tests or LLM prompts are for teaching/regression only.
    """

    def __init__(self, config: AnonymizerConfig | None = None) -> None:
        self.config = config or AnonymizerConfig()

    def analyze_text(
        self,
        text: str,
        language_decision: LanguageDecision | None = None,
        lang_flag: str | None = None,
        progress=None,  # Callable[[str], None] | None
        *,
        report_phases: bool = True,
    ) -> tuple[list[RecognizerResult], LanguageDecision]:
        def _p(msg: str) -> None:
            if progress and report_phases:
                progress(msg)

        flag = lang_flag if lang_flag is not None else self.config.lang
        # Rejoin PDF/OCR-split emails etc. so detectors see full surfaces
        text = repair_text_artifacts(text)

        if language_decision is None:
            _p("Detecting language…")
            decision = resolve_language(flag, text)
            _p(
                f"Language: {','.join(decision.detected) or '—'} "
                f"({decision.reason}) · NLP passes: {','.join(decision.nlp_passes)}"
            )
        else:
            decision = language_decision

        # extract mode: no entity detection
        if self.config.mode == "extract" or not self.config.effective_entities():
            if self.config.mode == "extract":
                _p("Mode extract — skipping redaction…")
            return [], decision

        entities = self.config.effective_entities()
        all_results: list[RecognizerResult] = []
        reg = getattr(self.config, "entity_registry", None) or builtin_entity_registry()
        model_overrides = getattr(self.config, "spacy_models", None) or {}

        # Neural NER (one pass per language in nlp_passes).
        # English and Swedish stay on spaCy. Finnish can switch to FinBERT.
        map_product = bool(getattr(self.config, "spacy_map_product_to_org", False))
        fi_backend = (
            getattr(self.config, "fi_ner_backend", "spacy") or "spacy"
        ).strip().casefold()
        for lang in decision.nlp_passes:
            if lang == "fi" and fi_backend == "finbert":
                _p("Neural NER (fi, finbert)…")
                try:
                    from anonymizer.anonymize.finbert_ner import finbert_entity_results

                    all_results.extend(
                        finbert_entity_results(
                            text,
                            entities,
                            model=getattr(self.config, "finbert_model", "")
                            or "Kansallisarkisto/finbert-ner",
                            offline=bool(getattr(self.config, "offline", False)),
                            allowlist=list(self.config.allowlist or []),
                        )
                    )
                    continue
                except Exception as exc:
                    logger.warning(
                        "FinBERT backend unavailable (%s); using spaCy fi.", exc
                    )
                    _p(f"FinBERT unavailable ({exc}); using spaCy fi…")
            _p(f"Neural NER ({lang})…")
            override = model_overrides.get(lang, "")
            all_results.extend(
                _spacy_ner_results(
                    text,
                    lang,
                    entities,
                    model_override=override,
                    map_product_to_org=map_product,
                    allowlist=list(self.config.allowlist or []),
                )
            )

        # Patterns + heuristics (+ config plugin recognizers)
        _p("Patterns & heuristics…")
        from anonymizer.anonymize.ner_meta import get_source, set_source

        pattern_hits = _pattern_results(
            text,
            entities,
            score_threshold=self.config.score_threshold,
            include_ner=False,
            config=self.config,
            nlp_passes=list(decision.nlp_passes),
        )
        for r in pattern_hits:
            if not get_source(r):
                expl = getattr(r, "analysis_explanation", None)
                rname = getattr(expl, "recognizer", None) if expl else None
                set_source(r, f"pattern:{rname}" if rname else "pattern")
        all_results.extend(pattern_hits)

        # Optional ONNX GLiNER — once, when English or Finnish NER is in play.
        passes = {p.casefold() for p in decision.nlp_passes}
        if getattr(self.config, "use_gliner", False) and passes & {"en", "fi"}:
            from anonymizer.anonymize.gliner_ner import gliner_entity_results

            _p("GLiNER entity layer…")
            try:
                raw_threshold = getattr(self.config, "gliner_threshold", 0.5)
                threshold = 0.5 if raw_threshold is None else float(raw_threshold)
                all_results.extend(
                    gliner_entity_results(
                        text,
                        entities,
                        model=getattr(self.config, "gliner_model", "")
                        or "urchade/gliner_multi_pii-v1",
                        threshold=threshold,
                        offline=bool(getattr(self.config, "offline", False)),
                        finnish_pass="fi" in passes,
                    )
                )
            except Exception as exc:
                _p(f"GLiNER layer skipped: {exc}")
                logger.warning("GLiNER layer skipped: %s", exc)

        # Optional LLM — the whole document, in overlapping chunks
        if self.config.use_llm:
            from anonymizer.anonymize.llm import chunk_text, llm_entity_results

            chunk_chars = int(getattr(self.config, "llm_chunk_chars", 12000) or 12000)
            chunk_overlap = int(getattr(self.config, "llm_chunk_overlap", 400) or 0)
            n_chunks = len(
                chunk_text(text, max_chars=chunk_chars, overlap=chunk_overlap)
            )
            _p(f"LLM entity layer ({self.config.llm_provider}, {n_chunks} chunks)…")
            try:
                all_results.extend(
                    llm_entity_results(
                        text,
                        entities,
                        provider=self.config.llm_provider,
                        model=self.config.llm_model,
                        ollama_url=self.config.ollama_url,
                        chunk_chars=chunk_chars,
                        chunk_overlap=chunk_overlap,
                    )
                )
            except Exception as exc:
                _p(f"LLM layer skipped: {exc}")
                logger.warning("LLM layer skipped: %s", exc)

        # User denylist (even in standard/strict when entities are set)
        if self.config.denylist:
            _p("Applying denylist…")
        all_results.extend(
            _denylist_hits(text, self.config.denylist, set(entities))
        )

        lex = getattr(self.config, "lexicon", None) or builtin_lexicon()

        _mark_gliner_agreement(text, all_results)
        _p("Merging entities…")
        merged = _merge_results(all_results, reg)
        merged = _retag_all_caps_org_names_to_person(text, merged)
        merged = _filter_field_labels(text, merged)
        merged = _filter_entity_false_positives(text, merged, lex)
        merged = _drop_noisy_surfaces(text, merged)

        # Propagate company stems + contract hereinafter aliases
        # (Oy Foo Ab (myöhemmin Foo) → Foo / Foota …)
        alias_bindings = []
        if "ORG" in entities:
            stems = collect_stems_from_results(text, merged)
            alias_bindings = find_org_alias_bindings(text, merged)
            stems = merge_stems_with_aliases(stems, alias_bindings)
            if stems:
                _p("Expanding company short forms…")
                merged = _merge_results(
                    merged + expand_org_stems_in_text(text, stems), reg
                )
                merged = _filter_entity_false_positives(text, merged, lex)

        merged = _allowlist_filter(text, merged, self.config.allowlist)

        # spaCy soft types: proposal unless corroborated (config).
        # GLiNER policy runs before person aliases so an uncorroborated
        # GLiNER name cannot seed a cluster and then corroborate itself.
        # A person_alias span that a GLiNER seed produced is also ignored.
        auto_mode = getattr(self.config, "spacy_auto_redact", "corroborated") or "corroborated"
        prop_score = float(getattr(self.config, "spacy_proposal_score", 0.55) or 0.55)
        gliner_mode = (
            getattr(self.config, "gliner_auto_redact", "corroborate") or "corroborate"
        )
        merged = _promote_corroborated_spacy(
            text,
            merged,
            auto_mode=auto_mode,
            proposal_score=prop_score,
        )
        merged = _apply_gliner_policy(
            text,
            merged,
            auto_mode=gliner_mode,
            proposal_score=prop_score,
        )
        if "PERSON" in entities:
            from anonymizer.anonymize.person_aliases import propagate_person_aliases

            _p("Linking person name forms…")
            merged = propagate_person_aliases(
                text, merged, langs=list(decision.nlp_passes)
            )
            merged = _allowlist_filter(text, merged, self.config.allowlist)
        return merged, decision

    def anonymize_text(
        self,
        text: str,
        lang_flag: str | None = None,
        progress=None,
    ) -> AnonymizeResult:
        # Same repaired surface for detection + placeholders
        text = repair_text_artifacts(text)
        results, decision = self.analyze_text(
            text, lang_flag=lang_flag, progress=progress
        )
        if progress:
            progress("Applying redactions…")
        auto_results, proposal_results = _split_auto_and_proposals(results)
        emap = EntityMap(
            registry=getattr(self.config, "entity_registry", None)
        )
        _bind_document_aliases(text, auto_results, emap, decision.nlp_passes)
        anonymized, entity_map, hits = apply_stable_placeholders(
            text, auto_results, entity_map=emap, style=self.config.redact_style
        )
        redaction_spans: list[tuple[int, int, int, str, str]] = []
        for hit in hits:
            span = _redaction_span(entity_map, hit, 0)
            if span is not None:
                redaction_spans.append(span)
        anonymized = apply_known_surfaces(
            anonymized, entity_map, style=self.config.redact_style
        )
        auto_ph = set(entity_map.reverse.keys())
        proposals, proposal_casings = _assign_proposal_placeholders(
            proposal_results, text, entity_map, auto_ph
        )
        mapping = dict(entity_map.reverse)
        hit_meta = _build_hit_meta(
            mapping,
            hits,
            proposal_results,
            text,
            proposals,
            decision.nlp_passes,
        )
        type_counts: dict[str, int] = {}
        seen_keys: set[tuple[str, str]] = set()
        for h in hits:
            key = (h.entity_type, normalize_entity_text(h.text))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            type_counts[h.entity_type] = type_counts.get(h.entity_type, 0) + 1

        return AnonymizeResult(
            anonymized_text=anonymized,
            entity_counts=type_counts,
            mapping=mapping,
            language=decision,
            hits=hits,
            mode=self.config.mode,
            redact_style=self.config.redact_style,
            proposals=proposals,
            hit_meta=hit_meta,
            alias_surfaces=_alias_surfaces_for_result(
                entity_map, proposal_casings
            ),
            redaction_spans=redaction_spans,
        )

    def anonymize_blocks(
        self,
        blocks_text_list: list[str],
        lang_flag: str | None = None,
        progress=None,
    ) -> tuple[list[str], AnonymizeResult]:
        """
        Anonymize blocks with a shared EntityMap.

        Runs detection **once** on the full joined document (fast path), then
        projects entity spans back onto each block for placeholder application.
        """
        def _p(msg: str) -> None:
            if progress:
                progress(msg)

        # Repair artifacts on each block so offsets match analysis
        blocks_text_list = [repair_text_artifacts(b) for b in blocks_text_list]
        ranges = _block_ranges(blocks_text_list, sep="\n\n")
        joined = "\n\n".join(blocks_text_list)
        flag = lang_flag if lang_flag is not None else self.config.lang
        n_blocks = sum(1 for b in blocks_text_list if b.strip())

        # extract: passthrough without NER/patterns
        if self.config.mode == "extract":
            _p(
                f"Extract only ({len(joined)} chars, {n_blocks} block(s)) — no redaction…"
            )
            decision = resolve_language(flag, joined) if joined.strip() else LanguageDecision(
                mode="forced" if flag and flag != "auto" else "auto",
                detected=[],
                nlp_passes=[],
                reason="extract mode",
            )
            summary = AnonymizeResult(
                anonymized_text=joined,
                entity_counts={},
                mapping={},
                language=decision,
                hits=[],
                mode="extract",
            )
            return list(blocks_text_list), summary

        _p(
            f"Analyzing full document ({len(joined)} chars, {n_blocks} block(s))…"
        )

        # Single-pass analysis (NER + patterns + optional LLM) — not per block
        results, decision = self.analyze_text(
            joined,
            lang_flag=flag,
            progress=progress,
            report_phases=True,
        )

        style = self.config.redact_style
        _p(
            "Applying redactions…"
            if style == "remove"
            else "Applying placeholders…"
        )
        auto_results, proposal_results = _split_auto_and_proposals(results)
        entity_map = EntityMap(
            registry=getattr(self.config, "entity_registry", None)
        )
        _bind_document_aliases(joined, auto_results, entity_map, decision.nlp_passes)
        all_hits: list[EntityHit] = []
        out_blocks: list[str] = []
        type_counts: dict[str, int] = {}
        seen_keys: set[tuple[str, str]] = set()
        redaction_spans: list[tuple[int, int, int, str, str]] = []

        for block_index, (block, (b_start, b_end)) in enumerate(
            zip(blocks_text_list, ranges, strict=True)
        ):
            if not block.strip():
                out_blocks.append(block)
                continue
            local = _project_results_to_block(auto_results, b_start, b_end)
            anon, entity_map, hits = apply_stable_placeholders(
                block, local, entity_map=entity_map, style=style
            )
            for hit in hits:
                span = _redaction_span(entity_map, hit, block_index)
                if span is not None:
                    redaction_spans.append(span)
            # Repeat known surfaces (e.g. signer name on later signature pages)
            anon = apply_known_surfaces(anon, entity_map, style=style)
            out_blocks.append(anon)
            for h in hits:
                all_hits.append(h)
                key = (h.entity_type, normalize_entity_text(h.text))
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                type_counts[h.entity_type] = type_counts.get(h.entity_type, 0) + 1

        # Final sweep: map may have grown during earlier blocks
        out_blocks = [
            apply_known_surfaces(b, entity_map, style=style) if b.strip() else b
            for b in out_blocks
        ]

        auto_ph = set(entity_map.reverse.keys())
        proposals, proposal_casings = _assign_proposal_placeholders(
            proposal_results, joined, entity_map, auto_ph
        )
        mapping = dict(entity_map.reverse)
        hit_meta = _build_hit_meta(
            mapping,
            all_hits,
            proposal_results,
            joined,
            proposals,
            decision.nlp_passes,
        )

        summary = AnonymizeResult(
            anonymized_text="\n\n".join(out_blocks),
            entity_counts=type_counts,
            mapping=mapping,
            language=decision,
            hits=all_hits,
            mode=self.config.mode,
            redact_style=style,
            proposals=proposals,
            hit_meta=hit_meta,
            alias_surfaces=_alias_surfaces_for_result(
                entity_map, proposal_casings
            ),
            redaction_spans=redaction_spans,
        )
        return out_blocks, summary
