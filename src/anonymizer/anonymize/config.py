"""Configuration defaults, mode presets, and YAML loading."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

# Avoid circular imports at type-check time for plugin list
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from presidio_analyzer import EntityRecognizer

from anonymizer.anonymize.domain_lexicon import (
    DEFAULT_ALLOWLIST_SEEDS,
    LexiconView,
    builtin_lexicon,
    merge_lexicon_extra,
)
from anonymizer.anonymize.entity_types import EntityTypeRegistry, builtin_entity_registry

# ---------------------------------------------------------------------------
# Entity presets per operating mode
# ---------------------------------------------------------------------------

# strict (default): full scrub — current product behaviour
STRICT_ENTITIES: list[str] = [
    "PERSON",
    "ORG",
    "EMAIL_ADDRESS",
    "PHONE_NUMBER",
    "LOCATION",  # residual geo from NER
    "STREET",  # structured street + house
    "CITY",  # locality next to postcode / address patterns
    "URL",
    "IP_ADDRESS",
    "CREDIT_CARD",
    "IBAN_CODE",
    "FI_HETU",
    "FI_BUSINESS_ID",
    "FI_VAT",  # ALV-numero / Finnish VAT ID (FI + 8 digits)
    "FI_LICENSE_PLATE",
    "LICENSE_PLATE",  # EU/US/generic (English NLP pass)
    "FI_POSTAL_CODE",
    "VEHICLE_VIN",  # 17-char VIN / valmistenumero (strict only)
]

# standard: identity-focused — people, contact, IDs, addresses; not companies/countries
STANDARD_ENTITIES: list[str] = [
    "PERSON",
    "EMAIL_ADDRESS",
    "PHONE_NUMBER",
    "STREET",
    "CITY",
    "FI_POSTAL_CODE",
    "IP_ADDRESS",
    "CREDIT_CARD",
    "IBAN_CODE",
    "FI_HETU",
]

# extract: no redaction (entity list unused)
EXTRACT_ENTITIES: list[str] = []

# Back-compat alias used across the codebase
DEFAULT_ENTITIES: list[str] = list(STRICT_ENTITIES)

VALID_MODES: tuple[str, ...] = ("extract", "standard", "strict")

# How to replace detected spans in the output body
VALID_REDACT_STYLES: tuple[str, ...] = ("placeholder", "remove")
_REDACT_STYLE_ALIASES: dict[str, str] = {
    "placeholder": "placeholder",
    "placeholders": "placeholder",
    "tags": "placeholder",
    "tag": "placeholder",
    "remove": "remove",
    "delete": "remove",
    "empty": "remove",
    "strip": "remove",
}

# Optional aliases accepted on CLI / YAML
_MODE_ALIASES: dict[str, str] = {
    "extract": "extract",
    "text": "extract",
    "plain": "extract",
    "standard": "standard",
    "normal": "standard",
    "pii": "standard",
    "strict": "strict",
    "full": "strict",
}

MODE_ENTITY_PRESETS: dict[str, list[str]] = {
    "extract": list(EXTRACT_ENTITIES),
    "standard": list(STANDARD_ENTITIES),
    "strict": list(STRICT_ENTITIES),
}

OPTIONAL_DATE_ENTITY = "DATE_TIME"

SPACY_MODELS = {
    "en": "en_core_web_lg",
    "fi": "fi_core_news_lg",
    "sv": "sv_core_news_lg",
}

# Lighter fallbacks if large models missing
SPACY_FALLBACKS = {
    "en": ["en_core_web_md", "en_core_web_sm"],
    "fi": ["fi_core_news_md", "fi_core_news_sm"],
    "sv": ["sv_core_news_md", "sv_core_news_sm"],
}

# Languages supported for --lang / auto-detect (spaCy NER + lingua)
SUPPORTED_LANGS: tuple[str, ...] = ("en", "fi", "sv")


@dataclass
class DenylistEntry:
    text: str
    entity_type: str = "ORG"


# Field labels + contract roles + legal collocations (not company catalogs).
# Users append via allowlist_extra; allowlist: still replaces defaults.
DEFAULT_ALLOWLIST: list[str] = list(DEFAULT_ALLOWLIST_SEEDS)


def normalize_mode(mode: str | None) -> str:
    """Map user mode string to a canonical mode name."""
    if not mode:
        return "strict"
    key = mode.strip().casefold()
    if key not in _MODE_ALIASES:
        raise ValueError(
            f"Unknown mode {mode!r}. Expected one of: "
            f"{', '.join(VALID_MODES)} "
            f"(aliases: text/plain→extract, normal/pii→standard, full→strict)."
        )
    return _MODE_ALIASES[key]


def normalize_redact_style(style: str | None) -> str:
    """Map user redaction style to placeholder | remove."""
    if not style:
        return "placeholder"
    key = style.strip().casefold()
    if key not in _REDACT_STYLE_ALIASES:
        raise ValueError(
            f"Unknown redact style {style!r}. Expected one of: "
            f"{', '.join(VALID_REDACT_STYLES)} "
            f"(aliases: tags→placeholder, delete/empty/strip→remove)."
        )
    return _REDACT_STYLE_ALIASES[key]


def entities_for_mode(
    mode: str, registry: EntityTypeRegistry | None = None
) -> list[str]:
    """Return a copy of the entity list for a canonical mode."""
    canonical = normalize_mode(mode)
    if registry is not None:
        return registry.codes_for_mode(canonical)
    return list(MODE_ENTITY_PRESETS[canonical])


@dataclass
class AnonymizerConfig:
    score_threshold: float = 0.5
    # Operating mode: extract | standard | strict (default strict)
    mode: str = "strict"
    entities: list[str] = field(default_factory=lambda: list(STRICT_ENTITIES))
    # True when YAML or CLI set an explicit entity list (overrides mode preset)
    entities_explicit: bool = False
    allowlist: list[str] = field(default_factory=lambda: list(DEFAULT_ALLOWLIST))
    # Appended after allowlist load (does not replace defaults)
    allowlist_extra: list[str] = field(default_factory=list)
    # Built-in domain FP lexicon ∪ optional YAML lexicon_extra
    lexicon: LexiconView = field(default_factory=builtin_lexicon)
    # Entity labels / priorities / mode membership (plugins register here)
    entity_registry: EntityTypeRegistry = field(default_factory=builtin_entity_registry)
    # Extra Presidio recognizers from YAML/Python plugins
    plugin_recognizers: list[Any] = field(default_factory=list)
    denylist: list[DenylistEntry] = field(default_factory=list)
    # Template packs (None = use builtin defaults; [] = no templates)
    templates_enabled: list[str] | None = None

    lang: str = "auto"
    # Optional spaCy primary model overrides: {lang: model_name}
    spacy_models: dict[str, str] = field(default_factory=dict)
    # Map Finnish spaCy PRODUCT → ORG (off by default; brands/goods noise)
    spacy_map_product_to_org: bool = False
    # Soft spaCy PERSON/ORG/LOCATION/CITY: corroborated | always | never
    spacy_auto_redact: str = "corroborated"
    # Merge stamp for uncorroborated spaCy soft proposals
    spacy_proposal_score: float = 0.55
    include_dates: bool = False
    # Optional LLM layer (off by default)
    use_llm: bool = False
    # Default local; remote requires explicit provider "xai"
    llm_provider: str = "ollama"  # ollama | xai | off
    llm_model: str | None = None
    ollama_url: str = "http://127.0.0.1:11434"
    # LLM prompt budget per call. The whole document is sent in chunks.
    llm_chunk_chars: int = 12000
    llm_chunk_overlap: int = 400
    # Optional ONNX GLiNER pass (off by default). English and Finnish names only.
    use_gliner: bool = False
    gliner_model: str = "urchade/gliner_multi_pii-v1"
    gliner_threshold: float = 0.5
    # corroborate | always | never — GLiNER-only spans are proposals by default
    gliner_auto_redact: str = "corroborate"
    # Set by the CLI --offline flag. Skips the GLiNER download and ONNX export.
    offline: bool = False
    # Finnish neural backend. English and Swedish stay on spaCy.
    fi_ner_backend: str = "spacy"
    finbert_model: str = "Kansallisarkisto/finbert-ner"
    # Keep PDF running headers/footers/page marks (default: strip them)
    keep_headers: bool = False
    # placeholder = [PERSON_1] tags (default); remove = delete the span
    redact_style: str = "placeholder"
    # Output: md (default) | source (native PDF/DOCX) | both
    output_format: str = "md"
    # Also write a reflowed PDF from anonymized Markdown ({stem}.anonymized.text.pdf)
    write_text_pdf: bool = False
    # Native PDF/DOCX: exit non-zero when search misses or post-verify residuals remain
    fail_on_native_miss: bool = False
    # If set (0–1), also fail when match_rate is below this value
    native_min_match_rate: float | None = None
    # Black-box letterhead/logo images on PDF page header/footer bands
    redact_letterhead_images: bool = False
    # Debug provenance: Review source chips + per-run findings log
    debug: bool = False

    def apply_mode(self, mode: str | None = None) -> None:
        """Set mode and refresh entities unless user overrode the entity list."""
        if mode is not None:
            self.mode = normalize_mode(mode)
        else:
            self.mode = normalize_mode(self.mode)
        if not self.entities_explicit:
            self.entities = entities_for_mode(self.mode, self.entity_registry)

    def effective_entities(self) -> list[str]:
        if self.mode == "extract":
            return []
        ents = list(self.entities)
        if self.include_dates and OPTIONAL_DATE_ENTITY not in ents:
            ents.append(OPTIONAL_DATE_ENTITY)
        return ents


class ConfigError(ValueError):
    """User-facing failure loading or interpreting a YAML config file."""


_GLINER_AUTO_REDACT = frozenset({"corroborate", "always", "never"})


_FI_NER_BACKENDS = frozenset({"spacy", "finbert"})


def validate_fi_ner_backend(mode: str) -> str:
    """Return ``spacy`` or ``finbert``, or raise ConfigError."""
    key = (mode or "").strip().casefold()
    if key not in _FI_NER_BACKENDS:
        raise ConfigError(
            "fi_ner_backend must be spacy|finbert, "
            f"got {mode!r}."
        )
    return key


def validate_gliner_auto_redact(mode: str) -> str:
    """Return a canonical gliner_auto_redact mode, or raise ConfigError."""
    key = (mode or "").strip().casefold()
    if key not in _GLINER_AUTO_REDACT:
        raise ConfigError(
            "gliner_auto_redact must be corroborate|always|never, "
            f"got {mode!r}."
        )
    return key


def validate_llm_chunking(chunk_chars: int, chunk_overlap: int) -> None:
    """Reject chunk settings that would truncate or stall the LLM pass."""
    if chunk_chars < 1000:
        raise ConfigError(
            f"llm_chunk_chars must be at least 1000, got {chunk_chars}."
        )
    if chunk_overlap < 0:
        raise ConfigError(
            f"llm_chunk_overlap must be zero or positive, got {chunk_overlap}."
        )
    # A snapped chunk is at least half of llm_chunk_chars. A larger overlap
    # is dropped on that cut, so the next chunk can miss the entity.
    if chunk_overlap >= chunk_chars // 2:
        raise ConfigError(
            f"llm_chunk_overlap ({chunk_overlap}) must be smaller than half of "
            f"llm_chunk_chars ({chunk_chars})."
        )


def _format_yaml_error(path: Path, exc: yaml.YAMLError) -> str:
    """Build a short, actionable message from a PyYAML exception."""
    mark = getattr(exc, "problem_mark", None)
    where = ""
    if mark is not None:
        # problem_mark is 0-based
        where = f" at line {mark.line + 1}, column {mark.column + 1}"
    problem = getattr(exc, "problem", None)
    if problem:
        detail = str(problem).strip().rstrip(".")
    else:
        detail = str(exc).strip().splitlines()[0]
    return (
        f"Invalid YAML in config file {path}{where}: {detail}. "
        f"Check indentation and quotes (see config.example.yaml)."
    )


def load_config(path: Path | None) -> AnonymizerConfig:
    cfg = AnonymizerConfig()
    if path is None:
        return cfg
    path = path.expanduser()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Cannot read config file {path}: {exc}") from exc

    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(_format_yaml_error(path, exc)) from exc

    if raw is None:
        data: dict[str, Any] = {}
    elif not isinstance(raw, dict):
        raise ConfigError(
            f"Config file {path} must be a YAML mapping (key: value pairs), "
            f"not a {type(raw).__name__}. See config.example.yaml."
        )
    else:
        data = raw

    try:
        if "score_threshold" in data:
            cfg.score_threshold = float(data["score_threshold"])
        if "mode" in data and data["mode"]:
            cfg.mode = normalize_mode(str(data["mode"]))
        if "entities" in data and data["entities"] is not None:
            cfg.entities = list(data["entities"])
            cfg.entities_explicit = True
        if "allowlist" in data and data["allowlist"] is not None:
            # YAML allowlist replaces defaults when provided (including empty list)
            cfg.allowlist = [str(x) for x in data["allowlist"]]
        if "allowlist_extra" in data and data["allowlist_extra"] is not None:
            cfg.allowlist_extra = [str(x) for x in data["allowlist_extra"]]
        if "lexicon_extra" in data and data["lexicon_extra"] is not None:
            extra = data["lexicon_extra"]
            if not isinstance(extra, dict):
                raise ConfigError(
                    f"lexicon_extra in {path} must be a mapping of lists "
                    f"(roles, legal_phrases, …), not {type(extra).__name__}."
                )
            cfg.lexicon = merge_lexicon_extra(extra)
            # Optional allowlist_seeds inside lexicon_extra append like allowlist_extra
            seeds = extra.get("allowlist_seeds")
            if seeds:
                for item in seeds:
                    s = str(item).strip()
                    if s:
                        cfg.allowlist_extra.append(s)
        if "spacy_models" in data and data["spacy_models"]:
            if not isinstance(data["spacy_models"], dict):
                raise ConfigError(
                    f"spacy_models in {path} must be a mapping of lang → model name"
                )
            cfg.spacy_models = {
                str(k).lower(): str(v) for k, v in data["spacy_models"].items() if v
            }
        if "spacy_map_product_to_org" in data:
            cfg.spacy_map_product_to_org = bool(data["spacy_map_product_to_org"])
        if "spacy_auto_redact" in data and data["spacy_auto_redact"]:
            mode = str(data["spacy_auto_redact"]).strip().casefold()
            if mode not in {"corroborated", "always", "never"}:
                raise ConfigError(
                    f"spacy_auto_redact in {path} must be corroborated|always|never, "
                    f"got {data['spacy_auto_redact']!r}"
                )
            cfg.spacy_auto_redact = mode
        if "spacy_proposal_score" in data and data["spacy_proposal_score"] is not None:
            cfg.spacy_proposal_score = float(data["spacy_proposal_score"])
        if "recognizers" in data and data["recognizers"] is not None:
            from anonymizer.anonymize.plugins import load_recognizer_plugins

            entries = data["recognizers"]
            if not isinstance(entries, list):
                raise ConfigError(
                    f"recognizers in {path} must be a list of path/module entries"
                )
            loaded = load_recognizer_plugins(
                entries,
                base_dir=path.parent,
                registry=cfg.entity_registry,
            )
            if loaded.errors:
                raise ConfigError(
                    "Failed to load recognizer plugin(s):\n  - "
                    + "\n  - ".join(loaded.errors)
                )
            cfg.plugin_recognizers = list(loaded.recognizers)
        if "denylist" in data and data["denylist"]:
            entries: list[DenylistEntry] = []
            for item in data["denylist"]:
                if isinstance(item, str):
                    entries.append(DenylistEntry(text=item, entity_type="ORG"))
                elif isinstance(item, dict):
                    entries.append(
                        DenylistEntry(
                            text=str(item.get("text", "")),
                            entity_type=str(item.get("entity_type", "ORG")),
                        )
                    )
            cfg.denylist = [e for e in entries if e.text]
        if "lang" in data and data["lang"]:
            cfg.lang = str(data["lang"])
        if "include_dates" in data:
            cfg.include_dates = bool(data["include_dates"])
        if "use_llm" in data:
            cfg.use_llm = bool(data["use_llm"])
        if "llm_provider" in data and data["llm_provider"]:
            cfg.llm_provider = str(data["llm_provider"])
        if "llm_model" in data:
            cfg.llm_model = str(data["llm_model"]) if data["llm_model"] else None
        if "ollama_url" in data and data["ollama_url"]:
            cfg.ollama_url = str(data["ollama_url"])
        if "llm_chunk_chars" in data and data["llm_chunk_chars"] is not None:
            cfg.llm_chunk_chars = int(data["llm_chunk_chars"])
        if "llm_chunk_overlap" in data and data["llm_chunk_overlap"] is not None:
            cfg.llm_chunk_overlap = int(data["llm_chunk_overlap"])
        validate_llm_chunking(cfg.llm_chunk_chars, cfg.llm_chunk_overlap)
        if "use_gliner" in data:
            cfg.use_gliner = bool(data["use_gliner"])
        if "gliner_model" in data and data["gliner_model"]:
            cfg.gliner_model = str(data["gliner_model"]).strip()
        if "gliner_threshold" in data and data["gliner_threshold"] is not None:
            cfg.gliner_threshold = float(data["gliner_threshold"])
        if "gliner_auto_redact" in data and data["gliner_auto_redact"]:
            cfg.gliner_auto_redact = validate_gliner_auto_redact(
                str(data["gliner_auto_redact"])
            )
        if "fi_ner_backend" in data and data["fi_ner_backend"]:
            cfg.fi_ner_backend = validate_fi_ner_backend(str(data["fi_ner_backend"]))
        if "finbert_model" in data and data["finbert_model"]:
            cfg.finbert_model = str(data["finbert_model"]).strip()
        if "keep_headers" in data:
            cfg.keep_headers = bool(data["keep_headers"])
        if "redact_style" in data and data["redact_style"]:
            cfg.redact_style = normalize_redact_style(str(data["redact_style"]))
        if "format" in data and data["format"] is not None:
            # Lazy import avoids circular import with output package at module load
            from anonymizer.output.native import (
                format_output_kinds,
                parse_output_formats,
            )

            cfg.output_format = format_output_kinds(parse_output_formats(data["format"]))
        if "output_format" in data and data["output_format"] is not None:
            from anonymizer.output.native import (
                format_output_kinds,
                parse_output_formats,
            )

            cfg.output_format = format_output_kinds(
                parse_output_formats(data["output_format"])
            )
        if "write_text_pdf" in data and data["write_text_pdf"]:
            # Compat: OR pdf into the format set
            from anonymizer.output.native import (
                format_output_kinds,
                parse_output_formats,
            )

            kinds = set(parse_output_formats(cfg.output_format))
            kinds.add("pdf")
            cfg.output_format = format_output_kinds(kinds)
            cfg.write_text_pdf = True
        if "fail_on_native_miss" in data:
            cfg.fail_on_native_miss = bool(data["fail_on_native_miss"])
        if "native_min_match_rate" in data and data["native_min_match_rate"] is not None:
            rate = float(data["native_min_match_rate"])
            if not 0.0 <= rate <= 1.0:
                raise ConfigError(
                    f"native_min_match_rate in {path} must be between 0 and 1"
                )
            cfg.native_min_match_rate = rate
        if "redact_letterhead_images" in data:
            cfg.redact_letterhead_images = bool(data["redact_letterhead_images"])
        if "debug" in data:
            cfg.debug = bool(data["debug"])
        # Template multi-select (ids). Explicit empty list = no packs.
        if "templates_enabled" in data and data["templates_enabled"] is not None:
            te = data["templates_enabled"]
            if not isinstance(te, list):
                raise ConfigError(
                    f"templates_enabled in {path} must be a list of template ids"
                )
            cfg.templates_enabled = [str(x).strip() for x in te if str(x).strip()]
        elif "templates" in data and data["templates"] is not None:
            te = data["templates"]
            if not isinstance(te, list):
                raise ConfigError(
                    f"templates in {path} must be a list of template ids"
                )
            cfg.templates_enabled = [str(x).strip() for x in te if str(x).strip()]
    except ConfigError:
        raise
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Invalid config in {path}: {exc}") from exc

    # Apply mode preset when entities were not explicitly listed
    # (includes plugin entity types registered into entity_registry)
    if not cfg.entities_explicit:
        cfg.entities = entities_for_mode(cfg.mode, cfg.entity_registry)
    # Normalize style even if default
    cfg.redact_style = normalize_redact_style(cfg.redact_style)
    from anonymizer.output.native import (
        format_output_kinds,
        parse_output_formats,
    )

    kinds = set(parse_output_formats(cfg.output_format))
    if cfg.write_text_pdf:
        kinds.add("pdf")
    cfg.output_format = format_output_kinds(kinds)
    cfg.write_text_pdf = "pdf" in kinds
    # Append extras without replacing the base list
    if cfg.allowlist_extra:
        seen = {a.casefold() for a in cfg.allowlist}
        for item in cfg.allowlist_extra:
            if item and item.casefold() not in seen:
                cfg.allowlist.append(item)
                seen.add(item.casefold())
    return cfg
