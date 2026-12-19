"""Optional Finnish FinBERT NER (Kansallisarkisto/finbert-ner).

The default Finnish backend stays spaCy. This module is the benchmark source
and the opt-in ``fi_ner_backend: finbert`` path. A missing package or model
raises ImportError so the caller can fall back; the benchmark prints the
error and still reports spaCy.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from presidio_analyzer import RecognizerResult

from anonymizer.anonymize.ner_meta import META_LANG, META_SOURCE, set_meta

logger = logging.getLogger(__name__)

DEFAULT_FINBERT_MODEL = "Kansallisarkisto/finbert-ner"
FINBERT_SCORE = 0.75
FINBERT_MAX_TOKENS = 512
FINBERT_STRIDE = 64

# Benchmark report. PRODUCT and EVENT stay themselves. NORP becomes NRP so
# it lines up with the spaCy label the rest of the app already uses.
BENCHMARK_LABELS = {
    "PERSON": "PERSON",
    "ORG": "ORG",
    "LOC": "LOCATION",
    "GPE": "LOCATION",
    "DATE": "DATE",
    "JON": "JON",
    "FIBC": "FIBC",
    "NORP": "NRP",
    "PRODUCT": "PRODUCT",
    "EVENT": "EVENT",
}

# Pipeline only. Structural IDs (Y-tunnus, HETU, …) stay on the rule recognizers.
PIPELINE_LABELS = {
    "PERSON": "PERSON",
    "ORG": "ORG",
    "LOC": "LOCATION",
    "GPE": "LOCATION",
}

_LOADED: dict[tuple[str, bool], tuple] = {}


def finbert_imports_ok() -> tuple[bool, str]:
    try:
        import transformers  # noqa: F401
    except ImportError:
        return False, "transformers is not installed (pip install 'anonymizer[finbert]')"
    try:
        import torch  # noqa: F401
    except ImportError:
        return False, "torch is not installed (pip install 'anonymizer[finbert]')"
    return True, "transformers and torch import"


def finbert_status() -> tuple[bool, str]:
    """Doctor helper. Never required for a working install."""
    ok, detail = finbert_imports_ok()
    if not ok:
        return False, f"optional — {detail}"
    return True, detail


def _downloads_blocked(offline: bool) -> bool:
    if offline:
        return True
    flag = (os.environ.get("HF_HUB_OFFLINE") or "").strip().casefold()
    return flag in {"1", "true", "yes", "on"}


def _split_bio(label: str) -> tuple[str, str]:
    raw = (label or "").strip()
    if not raw or raw.upper() == "O":
        return "", "O"
    if len(raw) > 2 and raw[1] == "-" and raw[0].upper() in {"B", "I", "S"}:
        return raw[2:], raw[0].upper()
    return raw, "B"


def spans_from_bio(
    tokens: list[tuple[int, int, str, float]],
) -> list[tuple[int, int, str, float]]:
    """Merge B-/I- pieces into ``(start, end, type, mean score)`` spans.

    An empty offset ``end <= start`` closes the open span. That keeps a
    window boundary from gluing two names together.
    """
    spans: list[tuple[int, int, str, float]] = []
    current: list | None = None

    def close() -> None:
        nonlocal current
        if current is None:
            return
        kind, start, end, scores = current
        if kind and end > start and scores:
            spans.append((start, end, kind, sum(scores) / len(scores)))
        current = None

    for start, end, label, score in tokens:
        if end <= start:
            close()
            continue
        kind, boundary = _split_bio(label)
        if not kind:
            close()
            continue
        if boundary == "B" or current is None or current[0] != kind:
            close()
            current = [kind, int(start), int(end), [float(score)]]
        else:
            current[2] = int(end)
            current[3].append(float(score))
    close()
    return spans


def _dedupe_spans(
    spans: list[tuple[int, int, str, float]],
) -> list[tuple[int, int, str, float]]:
    best: dict[tuple[str, int, int], float] = {}
    for start, end, kind, score in spans:
        key = (kind, start, end)
        if key not in best or score > best[key]:
            best[key] = score
    ordered = sorted(best, key=lambda item: (item[1], item[2], item[0]))
    return [(start, end, kind, best[(kind, start, end)]) for kind, start, end in ordered]


def _load_finbert(model_id: str, *, offline: bool):
    """Load tokenizer and token-classification weights. Cached per process."""
    from anonymizer.anonymize.hf_models import split_model_id

    repo, revision = split_model_id(model_id)
    key = (repo, revision, bool(offline))
    cached = _LOADED.get(key)
    if cached is not None:
        return cached
    from transformers import AutoModelForTokenClassification, AutoTokenizer

    local_only = _downloads_blocked(offline)
    tokenizer = AutoTokenizer.from_pretrained(
        repo,
        revision=revision,
        local_files_only=local_only,
        trust_remote_code=False,
    )
    net = AutoModelForTokenClassification.from_pretrained(
        repo,
        revision=revision,
        local_files_only=local_only,
        trust_remote_code=False,
        use_safetensors=True,
    )
    if hasattr(net, "eval"):
        net.eval()
    if hasattr(net, "to"):
        net.to("cpu")
    _LOADED[key] = (tokenizer, net)
    return tokenizer, net


def _label_name(config, label_id: int) -> str:
    mapping = getattr(config, "id2label", {}) or {}
    name = mapping.get(label_id, mapping.get(str(label_id), "O"))
    return str(name)


def _iter_windows(encoded):
    input_ids = encoded["input_ids"]
    if not input_ids:
        return
    if isinstance(input_ids[0], int):
        yield encoded
        return
    keys = list(encoded.keys())
    for index in range(len(input_ids)):
        yield {key: encoded[key][index] for key in keys}


def predict_token_labels(
    text: str,
    *,
    model: str = DEFAULT_FINBERT_MODEL,
    offline: bool = False,
) -> list[tuple[int, int, str, float]]:
    """Token offsets, BIO label, and class probability. Loads the model."""
    if not text.strip():
        return []
    import torch

    tokenizer, net = _load_finbert(model, offline=offline)
    encoded = tokenizer(
        text,
        return_offsets_mapping=True,
        return_overflowing_tokens=True,
        truncation=True,
        max_length=FINBERT_MAX_TOKENS,
        stride=FINBERT_STRIDE,
        padding=False,
    )
    rows: list[tuple[int, int, str, float]] = []
    for window in _iter_windows(encoded):
        ids = window["input_ids"]
        mask = window.get("attention_mask") or [1] * len(ids)
        offsets = window["offset_mapping"]
        input_ids = torch.tensor([ids], dtype=torch.long)
        attention = torch.tensor([mask], dtype=torch.long)
        with torch.no_grad():
            logits = net(input_ids=input_ids, attention_mask=attention).logits[0]
        probs = torch.softmax(logits, dim=-1)
        chosen = probs.argmax(dim=-1)
        for index, pair in enumerate(offsets):
            start, end = int(pair[0]), int(pair[1])
            label_id = int(chosen[index])
            rows.append((start, end, _label_name(net.config, label_id), float(probs[index, label_id])))
        rows.append((0, 0, "O", 0.0))
    return rows


def _drop_common_finnish(text: str, start: int, end: int, entity_type: str) -> bool:
    if entity_type not in {"PERSON", "ORG", "LOCATION"}:
        return False
    surface = text[start:end].strip()
    if len(surface.split()) != 1:
        return False
    try:
        from anonymizer.anonymize.voikko_fi import is_common_finnish_word
    except ImportError:
        return False
    return is_common_finnish_word(surface) is True


def _results_from_tokens(
    text: str,
    tokens: list[tuple[int, int, str, float]],
    *,
    label_for,
    score_for,
    source: str | None,
    entities: list[str] | None,
    drop_common: bool,
) -> list[RecognizerResult]:
    wanted = {str(name).upper() for name in entities} if entities else None
    hits: list[RecognizerResult] = []
    for start, end, kind, score in _dedupe_spans(spans_from_bio(tokens)):
        mapped = label_for(kind)
        if not mapped:
            continue
        if wanted is not None and mapped not in wanted:
            continue
        if start < 0 or end > len(text) or end <= start:
            continue
        if drop_common and _drop_common_finnish(text, start, end, mapped):
            continue
        hit = RecognizerResult(
            entity_type=mapped,
            start=start,
            end=end,
            score=float(score_for(score)),
        )
        if source:
            set_meta(hit, **{META_SOURCE: source, META_LANG: "fi"})
        hits.append(hit)
    return hits


def finbert_entity_results(
    text: str,
    entities: list[str],
    *,
    model: str = DEFAULT_FINBERT_MODEL,
    offline: bool = False,
    allowlist: list[str] | None = None,
) -> list[RecognizerResult]:
    """Finnish pipeline pass. Raises ImportError when the extra is missing."""
    ok, detail = finbert_imports_ok()
    if not ok:
        raise ImportError(detail)
    if not text.strip():
        return []
    from anonymizer.anonymize.engine import _blank_pre_ner_noise

    blanked = _blank_pre_ner_noise(text, allowlist)
    tokens = predict_token_labels(blanked, model=model or DEFAULT_FINBERT_MODEL, offline=offline)

    def label_for(kind: str) -> str | None:
        return PIPELINE_LABELS.get(kind.upper())

    return _results_from_tokens(
        text,
        tokens,
        label_for=label_for,
        score_for=lambda _score: FINBERT_SCORE,
        source="finbert:fi",
        entities=entities,
        drop_common=True,
    )


def finbert_benchmark_spans(
    text: str,
    *,
    model: str = DEFAULT_FINBERT_MODEL,
    offline: bool = False,
) -> list[RecognizerResult]:
    """Raw benchmark spans. No Voikko filter and no proposal scoring."""
    ok, detail = finbert_imports_ok()
    if not ok:
        raise ImportError(detail)
    tokens = predict_token_labels(text, model=model or DEFAULT_FINBERT_MODEL, offline=offline)

    def label_for(kind: str) -> str:
        return BENCHMARK_LABELS.get(kind.upper(), kind.upper())

    return _results_from_tokens(
        text,
        tokens,
        label_for=label_for,
        score_for=lambda score: score,
        source=None,
        entities=None,
        drop_common=False,
    )


def default_bench_paths() -> list[Path]:
    return [Path("samples/fi"), Path("samples/en")]


def collect_bench_files(paths: list[Path]) -> list[Path]:
    """Expand files and directories. Unknown suffixes are skipped."""
    from anonymizer.extract import SUPPORTED_EXTENSIONS

    files: list[Path] = []
    for raw in paths:
        path = raw.expanduser()
        if path.is_dir():
            for child in sorted(path.rglob("*")):
                if child.is_file() and child.suffix.lower() in SUPPORTED_EXTENSIONS:
                    files.append(child)
        elif path.is_file():
            files.append(path)
        else:
            raise FileNotFoundError(path)
    return files
