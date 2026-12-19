"""Optional LLM-assisted entity recognition (versatile ORG/PERSON/LOCATION).

Off by default. When enabled, surfaces are matched back into the source text
(no hard-coded entity catalogs — the model proposes spans).

Providers:
  - ``xai`` — SpaceXAI / xAI OpenAI-compatible API (``XAI_API_KEY``)
  - ``ollama`` — local Ollama HTTP API (offline-friendly)

Privacy: ``xai`` sends document text to a remote API. Prefer ``ollama`` for
fully local processing.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from presidio_analyzer import RecognizerResult

from anonymizer.anonymize.mapping import normalize_entity_text
from anonymizer.anonymize.ner_meta import set_source

logger = logging.getLogger(__name__)

DEFAULT_LLM_CHUNK_CHARS = 12000
DEFAULT_LLM_CHUNK_OVERLAP = 400
DEFAULT_OLLAMA_MODEL = "gemma4:e4b"
DEFAULT_XAI_MODEL = "grok-4.5"

# Bare format "json" is an object grammar on current Ollama: the model
# emits one {...} and the array parser drops it. A schema array asks for
# [...]. think:false is sent separately so a thinking model does not spend
# the call on reasoning. See _call_ollama for the HTTP 400 fallback.
_OLLAMA_ENTITY_SCHEMA: dict[str, Any] = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "type": {"type": "string"},
            "text": {"type": "string"},
        },
        "required": ["type", "text"],
    },
}

_LLM_ENTITY_MAP = {
    "PERSON": "PERSON",
    "PER": "PERSON",
    "ORG": "ORG",
    "ORGANIZATION": "ORG",
    "COMPANY": "ORG",
    "BRAND": "ORG",
    "LOCATION": "LOCATION",
    "LOC": "LOCATION",
    "GPE": "LOCATION",
    "ADDRESS": "LOCATION",
    "STREET": "STREET",
    "CITY": "CITY",
    "POSTAL": "FI_POSTAL_CODE",
    "POSTAL_CODE": "FI_POSTAL_CODE",
    "FI_POSTAL_CODE": "FI_POSTAL_CODE",
    "EMAIL": "EMAIL_ADDRESS",
    "EMAIL_ADDRESS": "EMAIL_ADDRESS",
    "PHONE": "PHONE_NUMBER",
    "PHONE_NUMBER": "PHONE_NUMBER",
    "URL": "URL",
    "IBAN": "IBAN_CODE",
    "IBAN_CODE": "IBAN_CODE",
}


# Synthetic few-shot examples for *teaching format only* — not a search list.
# The tool never greps for these strings in user documents.
_TEACHING_EXAMPLES = """
Example (illustrative only — extract from the real document below, not these):
Input snippet: "Contact Ada Example at ada@example.test about ACME WIDGETS OY at Road 1, 00100 City."
Output:
[
  {"type": "PERSON", "text": "Ada Example"},
  {"type": "EMAIL_ADDRESS", "text": "ada@example.test"},
  {"type": "ORG", "text": "ACME WIDGETS OY"},
  {"type": "STREET", "text": "Road 1"},
  {"type": "FI_POSTAL_CODE", "text": "00100"},
  {"type": "CITY", "text": "City"}
]
"""


@dataclass(frozen=True)
class TextChunk:
    """A slice of the document sent as one LLM call."""

    start: int
    end: int
    text: str


def _snap_boundary(text: str, start: int, hard_end: int, max_chars: int) -> int:
    """Cut at a paragraph, line, or sentence boundary inside the back half."""
    floor = start + max(1, max_chars // 2)
    if floor >= hard_end:
        return hard_end
    region = text[floor:hard_end]
    para = region.rfind("\n\n")
    if para >= 0:
        return floor + para + 2
    line = region.rfind("\n")
    if line >= 0:
        return floor + line + 1
    sentences = list(re.finditer(r"[.!?]\s", region))
    if sentences:
        return floor + sentences[-1].end()
    return hard_end


def _snap_forward(text: str, pos: int, limit: int) -> int:
    """Move a mid-word start forward to whitespace, without passing ``limit``."""
    if pos <= 0 or pos >= len(text) or pos >= limit:
        return pos
    if text[pos].isspace() or text[pos - 1].isspace():
        return pos
    window_end = min(len(text), pos + 40, limit)
    for i in range(pos, window_end):
        if text[i].isspace():
            nxt = i + 1
            if nxt <= limit:
                return nxt
            return pos
    return pos


def chunk_text(
    text: str,
    *,
    max_chars: int = DEFAULT_LLM_CHUNK_CHARS,
    overlap: int = DEFAULT_LLM_CHUNK_OVERLAP,
) -> list[TextChunk]:
    """Split ``text`` on paragraph, line, then sentence boundaries.

    Each chunk is at most ``max_chars``. Adjacent chunks overlap by about
    ``overlap`` characters so an entity that sits on a cut is whole in the
    next chunk. The slices together cover the document.
    """
    if max_chars < 1:
        max_chars = DEFAULT_LLM_CHUNK_CHARS
    if overlap < 0:
        overlap = 0
    if len(text) <= max_chars:
        return [TextChunk(0, len(text), text)]

    chunks: list[TextChunk] = []
    start = 0
    n = len(text)
    while start < n:
        hard_end = min(start + max_chars, n)
        if hard_end >= n:
            end = n
        else:
            end = _snap_boundary(text, start, hard_end, max_chars)
            if end <= start:
                end = hard_end
        chunks.append(TextChunk(start, end, text[start:end]))
        if end >= n:
            break
        # Never hand the next chunk a start that is still at this one.
        # A snap can make the piece shorter than the configured overlap.
        emitted = end - start
        if emitted <= 1:
            next_start = end
        else:
            keep = min(overlap, emitted - 1)
            next_start = end - keep
            nudged = _snap_forward(text, next_start, end)
            if start < nudged < end:
                next_start = nudged
        if next_start <= start:
            next_start = end
        start = next_start
    return chunks


def _build_prompt(text: str, entity_types: list[str]) -> str:
    types = ", ".join(entity_types)
    return (
        "You extract privacy-sensitive entities from documents for redaction.\n"
        "Return ONLY a JSON array (no markdown). Each item:\n"
        '  {"type": "<ENTITY_TYPE>", "text": "<exact substring from the document>"}\n'
        f"Allowed types: {types}\n"
        "Rules:\n"
        "- Copy entity text EXACTLY as it appears in the Document section "
        "(preserve casing and punctuation).\n"
        "- Include people, organisations/brands/companies, streets, cities,\n"
        "  postcodes, residual locations, emails, phones, URLs when present.\n"
        "- Prefer STREET + FI_POSTAL_CODE + CITY components over one LOCATION blob\n"
        "  when the address is structured.\n"
        "- Do not invent entities. Do not copy entities from the teaching example "
        "unless they also appear in the Document.\n"
        "- If nothing found, return [].\n"
        f"{_TEACHING_EXAMPLES}\n"
        "Document:\n"
        f"{text}"
    )


_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)

# Keys models use when they wrap the array in one object.
_WRAPPED_LIST_KEYS = (
    "entities",
    "results",
    "items",
    "data",
    "spans",
    "output",
    "matches",
)

_KNOWN_LLM_TYPES = frozenset(_LLM_ENTITY_MAP) | frozenset(_LLM_ENTITY_MAP.values())


def _strip_markdown_fence(raw: str) -> str:
    """Return the first fenced block, or text with a dangling fence removed."""
    match = _FENCE_RE.search(raw)
    if match:
        return match.group(1).strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw, count=1, flags=re.IGNORECASE)
        raw = re.sub(r"\s*```\s*$", "", raw)
    return raw.strip()


def _is_entity_dict(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    raw_type = item.get("type", item.get("entity_type"))
    surface = item.get("text", item.get("value"))
    if not isinstance(raw_type, str) or not isinstance(surface, str):
        return False
    if not raw_type.strip() or not surface.strip():
        return False
    return raw_type.strip().upper() in _KNOWN_LLM_TYPES


def _entity_dicts(items: list[Any]) -> list[dict[str, Any]]:
    return [item for item in items if _is_entity_dict(item)]


def _entities_from_value(data: Any) -> list[dict[str, Any]]:
    """Pull entity objects out of an array, one object, or a wrapped array."""
    if isinstance(data, list):
        return _entity_dicts(data)
    if not isinstance(data, dict):
        return []
    for key in _WRAPPED_LIST_KEYS:
        inner = data.get(key)
        if isinstance(inner, list):
            found = _entity_dicts(inner)
            if found:
                return found
        elif _is_entity_dict(inner):
            return [inner]
    if _is_entity_dict(data):
        return [data]
    # One unlabeled wrapper, e.g. {"answer": [...]}. More than one list is a guess.
    if len(data) == 1:
        only = next(iter(data.values()))
        if isinstance(only, list):
            return _entity_dicts(only)
        if _is_entity_dict(only):
            return [only]
    return []


def _json_values(raw: str) -> list[Any]:
    raw = raw.strip()
    if not raw:
        return []
    try:
        return [json.loads(raw)]
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    values: list[Any] = []
    index = 0
    length = len(raw)
    while index < length:
        if raw[index] not in "[{":
            index += 1
            continue
        try:
            value, end = decoder.raw_decode(raw, index)
        except json.JSONDecodeError:
            index += 1
            continue
        values.append(value)
        index = max(end, index + 1)
    return values


def _parse_json_array(raw: str) -> list[dict[str, Any]]:
    """Parse a model response into entity objects.

    Accepts a JSON array, a markdown fence around one, an object that wraps
    the array, and a single entity object (what Ollama JSON mode emits).
    Dicts that are not entities are dropped.
    """
    text = _strip_markdown_fence(raw.strip())
    for value in _json_values(text):
        items = _entities_from_value(value)
        if items:
            return items
    return []


def _surfaces_to_results(
    text: str,
    items: list[dict[str, Any]],
    wanted: set[str],
    score: float = 0.8,
    offset: int = 0,
) -> list[RecognizerResult]:
    results: list[RecognizerResult] = []
    for item in items:
        raw_type = str(item.get("type") or item.get("entity_type") or "").upper()
        mapped = _LLM_ENTITY_MAP.get(raw_type, raw_type)
        if wanted and mapped not in wanted:
            continue
        surface = str(item.get("text") or item.get("value") or "").strip()
        if len(surface) < 2:
            continue
        # Find all non-overlapping occurrences inside this chunk, then shift
        # them onto document offsets.
        start = 0
        while True:
            idx = text.find(surface, start)
            if idx < 0:
                # case-insensitive fallback for ALL CAPS variants
                idx = text.casefold().find(surface.casefold(), start)
                if idx < 0:
                    break
                surface_actual = text[idx : idx + len(surface)]
                # length may differ if casefold length differs (rare); use original surface length
                end = idx + len(surface_actual)
            else:
                end = idx + len(surface)
            hit = RecognizerResult(
                entity_type=mapped,
                start=idx + offset,
                end=end + offset,
                score=score,
            )
            set_source(hit, "llm")
            results.append(hit)
            start = end
    return results


def _span_iou(a: RecognizerResult, b: RecognizerResult) -> float:
    inter = max(0, min(a.end, b.end) - max(a.start, b.start))
    if inter <= 0:
        return 0.0
    union = (a.end - a.start) + (b.end - b.start) - inter
    if union <= 0:
        return 0.0
    return inter / union


def _contains(outer: RecognizerResult, inner: RecognizerResult) -> bool:
    return outer.start <= inner.start and outer.end >= inner.end and (
        outer.end - outer.start
    ) >= (inner.end - inner.start)


def dedupe_llm_results(
    text: str, results: list[RecognizerResult]
) -> list[RecognizerResult]:
    """Drop duplicate spans from overlapping chunks. Keep the longer span."""
    ordered = sorted(results, key=lambda r: (-(r.end - r.start), r.start, -r.score))
    kept: list[RecognizerResult] = []
    for hit in ordered:
        skip = False
        for i, existing in enumerate(kept):
            if hit.entity_type != existing.entity_type:
                continue
            if hit.start == existing.start and hit.end == existing.end:
                skip = True
                break
            if _contains(existing, hit):
                skip = True
                break
            if _contains(hit, existing):
                kept[i] = hit
                skip = True
                break
            same_surface = normalize_entity_text(
                text[hit.start : hit.end]
            ) == normalize_entity_text(text[existing.start : existing.end])
            if same_surface and _span_iou(hit, existing) >= 0.8:
                if hit.score > existing.score:
                    kept[i] = hit
                skip = True
                break
        if not skip:
            kept.append(hit)
    return sorted(kept, key=lambda r: (r.start, r.end))


def _call_xai(prompt: str, model: str) -> str:
    from openai import OpenAI

    api_key = os.environ.get("XAI_API_KEY") or os.environ.get("SPACEXAI_API_KEY")
    if not api_key:
        raise RuntimeError(
            "LLM provider 'xai' requires XAI_API_KEY in the environment."
        )
    client = OpenAI(api_key=api_key, base_url="https://api.x.ai/v1")
    # Prefer chat completions for broad compatibility
    resp = client.chat.completions.create(
        model=model,
        messages=[
            {
                "role": "system",
                "content": "You extract entities as JSON only.",
            },
            {"role": "user", "content": prompt},
        ],
        temperature=0,
    )
    return resp.choices[0].message.content or "[]"


def resolve_llm_model(provider: str, model: str | None) -> str:
    """Explicit model, then ANONYMIZER_LLM_MODEL, then the provider default."""
    if model and str(model).strip():
        return str(model).strip()
    env = (os.environ.get("ANONYMIZER_LLM_MODEL") or "").strip()
    if env:
        return env
    if (provider or "").lower().strip() == "xai":
        return DEFAULT_XAI_MODEL
    return DEFAULT_OLLAMA_MODEL


def is_loopback_url(url: str) -> bool:
    """True if URL host is localhost / 127.0.0.1 / ::1 (offline-safe Ollama)."""
    from urllib.parse import urlparse

    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host in {"localhost", "127.0.0.1", "::1"}


def _ollama_payload(
    model: str, prompt: str, *, schema: bool, think: bool
) -> dict[str, Any]:
    """Body for /api/generate. format is a schema array, never the string json."""
    payload: dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "stream": False,
        "options": {"temperature": 0},
    }
    if schema:
        payload["format"] = _OLLAMA_ENTITY_SCHEMA
    if think:
        # False disables reasoning tokens. The key is omitted on retry when
        # an older server rejects it.
        payload["think"] = False
    return payload


def _ollama_drop_rejected(
    message: str, *, schema: bool, think: bool
) -> tuple[bool, bool] | None:
    """Next (schema, think) flags after HTTP 400, or None if nothing to drop.

    A message that names think or format/schema drops those fields. An
    opaque 400 drops the schema first, then think, so a server that only
    dislikes one of them keeps the other.
    """
    text = message.lower()
    drop_schema = schema and ("format" in text or "schema" in text)
    drop_think = think and "think" in text
    if not drop_schema and not drop_think:
        if schema:
            drop_schema = True
        elif think:
            drop_think = True
        else:
            return None
    nxt = (schema and not drop_schema, think and not drop_think)
    if nxt == (schema, think):
        return None
    return nxt


def _http_error_text(exc: Any) -> str:
    raw: Any = b""
    try:
        raw = exc.read() or b""
    except Exception:
        raw = b""
    finally:
        close = getattr(exc, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                pass
    if isinstance(raw, (bytes, bytearray)):
        text = raw.decode("utf-8", errors="replace")
    else:
        text = str(raw)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict) and parsed.get("error"):
        text = str(parsed["error"])
    reason = getattr(exc, "reason", "") or getattr(exc, "msg", "") or ""
    return f"{text}\n{reason}".strip()


# A generate response is a short JSON document. Anything larger is refused
# before it is decoded, so a hostile local server cannot pin the process.
MAX_OLLAMA_RESPONSE_BYTES = 2 * 1024 * 1024


class _NoOffHostRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block a 3xx whose Location is not this machine.

    ``urlopen`` follows redirects by default. A loopback Ollama that answers
    302 to another host would otherwise receive the document body again.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if not is_loopback_url(newurl):
            raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _ollama_opener() -> urllib.request.OpenerDirector:
    """Opener that ignores HTTP_PROXY and refuses off-host redirects.

    An empty ProxyHandler replaces the env-reading default. Loopback Ollama
    must not send the document to whatever proxy the shell inherited.
    """
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoOffHostRedirectHandler(),
    )


def _post_ollama(base_url: str, payload: dict[str, Any]) -> str:
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/generate",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    opener = _ollama_opener()
    with opener.open(req, timeout=120) as resp:
        raw = resp.read(MAX_OLLAMA_RESPONSE_BYTES + 1)
    if len(raw) > MAX_OLLAMA_RESPONSE_BYTES:
        raise urllib.error.URLError(
            f"Ollama response exceeds {MAX_OLLAMA_RESPONSE_BYTES} bytes"
        )
    body = json.loads(raw.decode("utf-8"))
    return str(body.get("response") or "[]")


def _call_ollama(prompt: str, model: str, base_url: str) -> str:
    import urllib.error

    schema = True
    think = True
    while True:
        payload = _ollama_payload(model, prompt, schema=schema, think=think)
        try:
            return _post_ollama(base_url, payload)
        except urllib.error.HTTPError as exc:
            if exc.code != 400:
                raise
            message = _http_error_text(exc)
            nxt = _ollama_drop_rejected(message, schema=schema, think=think)
            if nxt is None:
                raise
            schema, think = nxt
            detail = message.splitlines()[0][:180] if message else "HTTP 400"
            logger.debug("Ollama rejected the generate request (%s); retrying", detail)


def llm_entity_results(
    text: str,
    entity_types: list[str],
    *,
    provider: str = "ollama",
    model: str | None = None,
    ollama_url: str = "http://127.0.0.1:11434",
    chunk_chars: int = DEFAULT_LLM_CHUNK_CHARS,
    chunk_overlap: int = DEFAULT_LLM_CHUNK_OVERLAP,
) -> list[RecognizerResult]:
    """Run optional LLM entity extraction and map surfaces back to offsets.

    The document is split into overlapping chunks. Each chunk is sent whole.
    Spans are mapped from the chunk back to document offsets and de-duplicated.
    """
    if not text.strip():
        return []
    provider = (provider or "ollama").lower().strip()
    if provider in {"off", "none", "false", "0"}:
        return []

    # Types the LLM is asked about (human-friendly + structural)
    ask_types = [
        t
        for t in entity_types
        if t
        in {
            "PERSON",
            "ORG",
            "LOCATION",
            "STREET",
            "CITY",
            "FI_POSTAL_CODE",
            "EMAIL_ADDRESS",
            "PHONE_NUMBER",
            "URL",
            "IBAN_CODE",
        }
    ]
    if not ask_types:
        ask_types = ["PERSON", "ORG", "STREET", "CITY", "LOCATION"]

    wanted = set(entity_types)
    found: list[RecognizerResult] = []
    for chunk in chunk_text(text, max_chars=chunk_chars, overlap=chunk_overlap):
        prompt = _build_prompt(chunk.text, ask_types)
        try:
            resolved = resolve_llm_model(provider, model)
            if provider == "xai":
                raw = _call_xai(prompt, resolved)
            elif provider == "ollama":
                raw = _call_ollama(
                    prompt,
                    resolved,
                    ollama_url,
                )
            else:
                raise RuntimeError(
                    f"Unknown LLM provider {provider!r}. Use xai, ollama, or off."
                )
        except Exception as exc:
            logger.warning(
                "LLM entity extraction failed on chunk %s-%s: %s",
                chunk.start,
                chunk.end,
                exc,
            )
            continue
        items = _parse_json_array(raw)
        found.extend(
            _surfaces_to_results(
                chunk.text, items, wanted, score=0.82, offset=chunk.start
            )
        )
    return dedupe_llm_results(text, found)
