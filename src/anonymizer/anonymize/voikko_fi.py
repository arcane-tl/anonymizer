"""Optional libvoikko helper for Finnish common-word vs proper-name checks."""

from __future__ import annotations

import logging
import os
import sys
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

# Voikko CLASS values that indicate a proper name (do not treat as common word)
_NAME_CLASSES = frozenset(
    {
        "etunimi",
        "sukunimi",
        "paikannimi",
        "nimi",
    }
)


def _dictionary_path() -> str | None:
    """Point the Python binding at a known library and return a dictionary root.

    The root is the directory that contains ``5/mor-standard``. ``None`` lets
    libvoikko use its default search (Homebrew on macOS).
    """
    try:
        import libvoikko  # type: ignore
    except ImportError:
        return None

    explicit = (os.environ.get("ANONYMIZER_VOIKKO_DIR") or "").strip()
    if sys.platform == "win32":
        candidates: list[Path] = []
        if explicit:
            candidates.append(Path(explicit))
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "voikko")
        candidates.append(Path(sys.executable).resolve().parent / "voikko")
        for folder in candidates:
            if (folder / "libvoikko-1.dll").is_file():
                if hasattr(os, "add_dll_directory"):
                    os.add_dll_directory(str(folder))
                libvoikko.Voikko.setLibrarySearchPath(str(folder))
                if (folder / "5").is_dir():
                    return str(folder)
                return None
        return None

    if sys.platform == "darwin":
        for libdir in (explicit, "/opt/homebrew/lib", "/usr/local/lib"):
            if not libdir:
                continue
            if (Path(libdir) / "libvoikko.1.dylib").is_file():
                libvoikko.Voikko.setLibrarySearchPath(libdir)
                break
        for folder in (
            Path("/opt/homebrew/lib/voikko"),
            Path("/usr/local/lib/voikko"),
            Path.home() / ".voikko",
        ):
            if (folder / "5").is_dir():
                return str(folder)
    return None


@lru_cache(maxsize=1)
def voikko_available() -> tuple[bool, str]:
    """Return (ok, detail) for doctor / soft-skip."""
    try:
        import libvoikko  # type: ignore
    except ImportError:
        return False, "libvoikko Python package not installed"
    try:
        v = libvoikko.Voikko("fi", _dictionary_path())
    except Exception as exc:  # pragma: no cover - depends on system dicts
        return False, f"Voikko fi dictionary unavailable: {exc}"
    try:
        v.terminate()
    except Exception:
        pass
    return True, "libvoikko fi ok"


def voikko_install_check() -> tuple[bool, str]:
    """Installer and doctor gate.

    Passes only when Voikko loads and the common Finnish word ``kissa``
    analyzes as a non-name. The detail says which part failed.
    """
    ok, detail = voikko_available()
    if not ok:
        return False, detail
    result = is_common_finnish_word("kissa")
    if result is True:
        return True, "kissa analyzes as a Finnish word"
    return False, f"kissa did not analyze as a Finnish word ({result!r})"


@lru_cache(maxsize=1)
def _voikko():
    import libvoikko  # type: ignore

    return libvoikko.Voikko("fi", _dictionary_path())


def is_common_finnish_word(surface: str) -> bool | None:
    """True if Voikko analyzes *surface* as a normal Finnish word (not a name).

    Returns ``None`` when Voikko is unavailable (caller should skip this gate).
    Returns ``False`` when unknown to Voikko or only name-class analyses exist.
    """
    word = (surface or "").strip()
    if not word or any(ch.isspace() for ch in word):
        return False
    ok, _ = voikko_available()
    if not ok:
        return None
    try:
        analyses = _voikko().analyze(word)
    except Exception as exc:  # pragma: no cover
        logger.debug("Voikko analyze failed for %r: %s", word, exc)
        return None
    if not analyses:
        return False
    classes = [str(a.get("CLASS", "")).casefold() for a in analyses]
    # Any name-class reading (etunimi / paikannimi / …) → possible proper name.
    # Avoids dropping brands like Nokia that also analyze as a common noun.
    if any(c in _NAME_CLASSES for c in classes):
        return False
    # Only non-name analyses → common word / compound
    if any(c and c not in _NAME_CLASSES for c in classes):
        return True
    return False


# Given name / surname / generic name. These beat a common-noun reading.
_STRICT_LEMMA_CLASSES = frozenset({"etunimi", "sukunimi", "nimi"})
# Used only when Voikko has no strict name reading (inflected surnames that
# the dictionary files as a noun or a place).
_LOOSE_LEMMA_CLASSES = frozenset(
    {"nimisana", "paikannimi", "laatusana", "nimisana_laatusana"}
)


def _analyze_word(word: str) -> list[dict] | None:
    """Voikko analyses, or ``None`` when Voikko itself is unavailable."""
    token = (word or "").strip()
    if not token or any(ch.isspace() for ch in token):
        return []
    ok, _detail = voikko_available()
    if not ok:
        return None
    try:
        return list(_voikko().analyze(token) or [])
    except Exception as exc:  # pragma: no cover
        logger.debug("Voikko analyze failed for %r: %s", token, exc)
        return None


def _class_of(analysis: dict) -> str:
    return str(analysis.get("CLASS") or "").casefold()


def _preferred_analyses(analyses: list[dict]) -> list[dict]:
    strict = [a for a in analyses if _class_of(a) in _STRICT_LEMMA_CLASSES]
    if strict:
        return strict
    return [a for a in analyses if _class_of(a) in _LOOSE_LEMMA_CLASSES]


def _raw_baseform(analysis: dict, surface: str) -> str:
    raw = str(analysis.get("BASEFORM") or "").strip()
    if raw:
        return raw
    sijamuoto = str(analysis.get("SIJAMUOTO") or "").casefold()
    number = str(analysis.get("NUMBER") or "").casefold()
    if (not sijamuoto or sijamuoto == "nimento") and number != "plural":
        return surface
    return ""


def _display_lemma(raw: str, surface: str) -> str:
    """Capitalize a lowercase noun lemma when the surface is a name token."""
    if not raw or raw != raw.casefold() or not surface[:1].isupper():
        return raw
    parts: list[str] = []
    for part in raw.split("-"):
        if not part:
            parts.append(part)
            continue
        parts.append(part[:1].upper() + part[1:])
    return "-".join(parts)


def _forms_from_analyses(analyses: list[dict], surface: str) -> list[str]:
    forms: list[str] = []
    seen: set[str] = set()
    for analysis in _preferred_analyses(analyses):
        raw = _raw_baseform(analysis, surface)
        if not raw:
            continue
        display = _display_lemma(raw, surface)
        key = display.casefold()
        if key in seen:
            continue
        seen.add(key)
        forms.append(display)
    return forms


def _pick_canonical(surface: str, forms: list[str]) -> str:
    """Longest baseform that is a prefix of *surface*, else the longest."""
    folded = surface.casefold()
    prefixes = [form for form in forms if folded.startswith(form.casefold())]
    pool = prefixes or list(forms)
    return max(pool, key=lambda form: (len(form.casefold()), form.casefold()))


def lemma_forms(surface: str) -> list[str] | None:
    """Every preferred BASEFORM for *surface*.

    ``None`` when Voikko is unavailable. A strict name class wins over a
    common noun, so a case form that is both a given name and something else
    keeps the name lemmas — all of them, when Voikko offers more than one.
    Noun and place lemmas are used only when no strict reading exists.
    """
    word = (surface or "").strip()
    if not word or any(ch.isspace() for ch in word):
        return []
    analyses = _analyze_word(word)
    if analyses is None:
        return None
    forms = _forms_from_analyses(analyses, word)
    if forms or "-" not in word or word.startswith("-"):
        return forms
    parts = [part for part in word.split("-") if part]
    if len(parts) < 2:
        return forms
    pieces: list[str] = []
    for part in parts:
        part_analyses = _analyze_word(part)
        if part_analyses is None:
            return None
        part_forms = _forms_from_analyses(part_analyses, part)
        if not part_forms:
            return []
        pieces.append(_pick_canonical(part, part_forms))
    return ["-".join(pieces)]


def canonical_baseform(surface: str) -> str | None:
    """One display lemma: the longest baseform that prefixes the surface."""
    forms = lemma_forms(surface)
    if not forms:
        return None
    return _pick_canonical(surface, forms)


def match_lemmas(surface: str) -> set[str] | None:
    """Casefolded preferred baseforms. ``None`` when Voikko is down."""
    forms = lemma_forms(surface)
    if forms is None:
        return None
    return {form.casefold() for form in forms}


def strict_person_reading(surface: str) -> bool | None:
    """True when an analysis is a given name, a surname, or a generic name.

    ``False`` when Voikko returned analyses and none of those classes appear.
    ``None`` when Voikko is down or the token has no analysis. Callers must
    not treat ``None`` as "this is a common noun".
    """
    analyses = _analyze_word((surface or "").strip())
    if not analyses:
        return None
    return any(_class_of(analysis) in _STRICT_LEMMA_CLASSES for analysis in analyses)


def is_finnish_given_name(surface: str) -> bool | None:
    """True only when some analysis has ``CLASS == etunimi``.

    ``None`` when Voikko is unavailable. A surname or a common noun is not
    enough, even if it is capitalized.
    """
    word = (surface or "").strip()
    analyses = _analyze_word(word)
    if analyses is None:
        return None
    if any(_class_of(analysis) == "etunimi" for analysis in analyses):
        return True
    if analyses or "-" not in word or word.startswith("-"):
        return False
    parts = [part for part in word.split("-") if part]
    if len(parts) < 2:
        return False
    flags = [is_finnish_given_name(part) for part in parts]
    if any(flag is None for flag in flags):
        return None
    return any(bool(flag) for flag in flags)


def has_common_reading(surface: str) -> bool | None:
    """True when any analysis is outside the proper-name classes.

    ``None`` when Voikko is unavailable. A place-name class counts as a name,
    not as a common word.
    """
    analyses = _analyze_word((surface or "").strip())
    if analyses is None:
        return None
    return any(
        _class_of(analysis) and _class_of(analysis) not in _NAME_CLASSES
        for analysis in analyses
    )


def all_tokens_common_finnish(tokens: list[str]) -> bool | None:
    """True if every token is a Voikko common word.

    Returns ``None`` when Voikko is unavailable or any token is inconclusive
    (``None``). Returns ``False`` if any token is not a common word.
    """
    cleaned = [t.strip(".,;:'\"()[]") for t in tokens if t and t.strip()]
    cleaned = [t for t in cleaned if t and not t.isdigit()]
    if not cleaned:
        return False
    ok, _ = voikko_available()
    if not ok:
        return None
    results: list[bool] = []
    for tok in cleaned:
        # Hyphenated compounds: require each side common when both alphabetic
        if "-" in tok and not tok.startswith("-"):
            parts = [p for p in tok.split("-") if p]
            if len(parts) >= 2 and all(p.isalpha() for p in parts):
                part_flags = [is_common_finnish_word(p) for p in parts]
                if any(f is None for f in part_flags):
                    return None
                if all(f is True for f in part_flags):
                    results.append(True)
                    continue
                results.append(False)
                continue
        flag = is_common_finnish_word(tok)
        if flag is None:
            return None
        results.append(bool(flag))
    if not results:
        return False
    return all(results)
