"""Optional ONNX GLiNER pass (urchade/gliner_multi_pii-v1).

Off unless ``use_gliner`` is set. A missing package, a missing ONNX file, or a
failed load logs a warning and returns no hits. Structural IDs stay on the
Finnish rule recognizers: this layer only emits person, organization, and address.
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

from presidio_analyzer import RecognizerResult

from anonymizer.anonymize.hf_models import has_parent_segment, split_model_id
from anonymizer.anonymize.ner_meta import META_GLINER_RAW, META_SOURCE, set_meta

logger = logging.getLogger(__name__)

DEFAULT_GLINER_MODEL = "urchade/gliner_multi_pii-v1"
GLINER_SCORE_CAP = 0.74
GLINER_LABEL_MAP = {
    "person": "PERSON",
    "organization": "ORG",
    "address": "LOCATION",
}


def gliner_cache_dir(model: str) -> Path:
    """Local ONNX directory for a hub id (``~/.cache/anonymizer/gliner/...``).

    Rejects absolute paths and any ``..`` segment, then checks the resolved
    directory still sits under the cache root. Does not create the directory.
    """
    raw = (model or "").strip()
    if "@" in raw:
        raw = raw.split("@", 1)[0].strip()
    if (
        not raw
        or raw.startswith(("/", "~", "\\"))
        or "\\" in raw
        or has_parent_segment(raw)
        or "://" in raw
    ):
        raise ValueError(f"unsafe model id: {model!r}")
    parts = [part for part in raw.strip("/").split("/") if part and part != "."]
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"unsafe model id: {model!r}")
    cache_root = Path.home().joinpath(".cache", "anonymizer", "gliner")
    dest = cache_root.joinpath(*parts)
    try:
        resolved = dest.resolve()
        root = cache_root.resolve()
    except OSError as exc:
        raise ValueError(f"unsafe model id: {model!r}") from exc
    if not resolved.is_relative_to(root):
        raise ValueError(f"unsafe model id: {model!r}")
    return dest


def _onnx_ready(directory: Path) -> bool:
    return (directory / "model.onnx").is_file() and (directory / "gliner_config.json").is_file()


def _imports_ok() -> tuple[bool, str]:
    try:
        import gliner  # noqa: F401
    except ImportError:
        return False, "gliner is not installed (pip install 'anonymizer[gliner]')"
    try:
        import onnxruntime  # noqa: F401
    except ImportError:
        return False, "onnxruntime is not installed (pip install 'anonymizer[gliner]')"
    return True, "gliner and onnxruntime import"


def gliner_status(model: str | None = None) -> tuple[bool, str]:
    """Doctor helper. Never required for a working install."""
    ok, detail = _imports_ok()
    if not ok:
        return False, f"optional — {detail}"
    chosen = (model or DEFAULT_GLINER_MODEL).strip()
    path = Path(chosen).expanduser()
    directory = path if path.is_dir() else gliner_cache_dir(chosen)
    if _onnx_ready(directory):
        return True, str(directory)
    return False, f"optional — ONNX weights not prepared ({directory})"


def downloads_blocked(offline: bool) -> bool:
    if offline:
        return True
    flag = (os.environ.get("HF_HUB_OFFLINE") or "").strip().casefold()
    return flag in {"1", "true", "yes", "on"}


def prepare_gliner_onnx(model_id: str, dest: Path) -> None:
    """Download the pinned PyTorch repo and write ``model.onnx`` into ``dest``.

    The installed ``gliner`` package must provide ``export_to_onnx``. Callers
    skip this when offline. ``dest`` has to resolve inside the GLiNER cache.
    ``GLiNER.from_pretrained`` takes ``revision`` but rejects
    ``use_safetensors`` and ``trust_remote_code`` (they are not constructor
    arguments). This export path loads ``model.safetensors`` itself and does
    not turn remote code on.
    """
    repo, revision = split_model_id(model_id)
    cache_root = Path.home().joinpath(".cache", "anonymizer", "gliner").resolve()
    resolved = Path(dest).resolve()
    if not resolved.is_relative_to(cache_root):
        raise ValueError(f"GLiNER cache path escapes {cache_root}: {dest}")
    resolved.mkdir(parents=True, exist_ok=True)
    from gliner import GLiNER

    model = GLiNER.from_pretrained(repo, map_location="cpu", revision=revision)
    dest = resolved
    export = getattr(model, "export_to_onnx", None)
    if export is None:
        raise RuntimeError(
            "This gliner build has no export_to_onnx. "
            f"Place model.onnx and gliner_config.json in {dest}."
        )
    export(dest)
    onnx_path = dest / "model.onnx"
    if not onnx_path.is_file():
        found = sorted(dest.glob("*.onnx"))
        if not found:
            raise RuntimeError(f"ONNX export wrote no .onnx file in {dest}")
        shutil.copyfile(found[0], onnx_path)
    if not (dest / "gliner_config.json").is_file():
        raise RuntimeError(f"ONNX export did not write gliner_config.json in {dest}")


def resolve_gliner_model(model: str, *, offline: bool) -> str | None:
    """Return a directory GLiNER can load with ``load_onnx_model=True``."""
    chosen = (model or DEFAULT_GLINER_MODEL).strip()
    if has_parent_segment(chosen) or "\\" in chosen or "://" in chosen:
        raise ValueError(f"unsafe model id: {model!r}")
    path = Path(chosen).expanduser()
    # A local directory that does not walk upward is used as-is.
    if path.is_dir():
        if _onnx_ready(path):
            return str(path)
        logger.warning("GLiNER layer skipped: %s has no model.onnx", path)
        return None
    if path.is_absolute() or chosen.startswith("~"):
        logger.warning("GLiNER layer skipped: %s is not a directory", path)
        return None
    # Validate before the download try, so a bad id is not swallowed.
    repo, revision = split_model_id(chosen)
    cache = gliner_cache_dir(repo)
    if _onnx_ready(cache):
        return str(cache)
    if downloads_blocked(offline):
        logger.warning(
            "GLiNER layer skipped: ONNX weights are not in %s and downloads are off.",
            cache,
        )
        return None
    try:
        prepare_gliner_onnx(f"{repo}@{revision}", cache)
    except ValueError:
        raise
    except Exception as exc:
        logger.warning("GLiNER layer skipped: %s", exc)
        return None
    if not _onnx_ready(cache):
        logger.warning("GLiNER layer skipped: export did not write model.onnx in %s", cache)
        return None
    return str(cache)


def _load_recognizer(model_dir: str, threshold: float):
    from presidio_analyzer.predefined_recognizers import GLiNERRecognizer

    recognizer = GLiNERRecognizer(
        model_name=model_dir,
        entity_mapping=dict(GLINER_LABEL_MAP),
        flat_ner=True,
        multi_label=False,
        threshold=threshold,
        map_location="cpu",
        load_onnx_model=True,
        onnx_model_file="model.onnx",
        chunk_size=1000,
        chunk_overlap=100,
    )
    recognizer.load()
    return recognizer


def _keep_surface(text: str, start: int, end: int, entity_type: str, *, finnish_pass: bool) -> bool:
    surface = text[start:end].strip()
    if len(surface) < 2:
        return False
    if not finnish_pass or entity_type not in {"PERSON", "ORG", "LOCATION"}:
        return True
    if len(surface.split()) != 1:
        return True
    try:
        from anonymizer.anonymize.voikko_fi import is_common_finnish_word
    except ImportError:
        return True
    common = is_common_finnish_word(surface)
    # None means Voikko is missing: keep the hit, same as the spaCy path.
    return common is not True


def _stamp(hit: RecognizerResult) -> RecognizerResult:
    raw = float(hit.score)
    set_meta(hit, **{META_SOURCE: "gliner", META_GLINER_RAW: raw})
    hit.score = min(raw, GLINER_SCORE_CAP)
    return hit


def gliner_entity_results(
    text: str,
    entities: list[str],
    *,
    model: str = DEFAULT_GLINER_MODEL,
    threshold: float = 0.5,
    offline: bool = False,
    finnish_pass: bool = False,
) -> list[RecognizerResult]:
    """Run GLiNER. Any failure returns an empty list and a warning."""
    if not text.strip():
        return []
    ok, detail = _imports_ok()
    if not ok:
        logger.warning("GLiNER layer skipped: %s", detail)
        return []
    model_dir = resolve_gliner_model(model, offline=offline)
    if not model_dir:
        return []
    try:
        recognizer = _load_recognizer(model_dir, threshold)
        found = recognizer.analyze(text, entities=entities)
    except Exception as exc:
        logger.warning("GLiNER layer skipped: %s", exc)
        return []
    allowed = {"PERSON", "ORG", "LOCATION"}
    if entities:
        allowed &= {str(name).upper() for name in entities}
    kept: list[RecognizerResult] = []
    for hit in found:
        if hit.entity_type not in allowed:
            continue
        if not _keep_surface(text, hit.start, hit.end, hit.entity_type, finnish_pass=finnish_pass):
            continue
        kept.append(_stamp(hit))
    return kept
