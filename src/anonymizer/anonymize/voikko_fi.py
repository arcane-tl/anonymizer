"""Optional libvoikko helper for Finnish common-word vs proper-name checks."""

from __future__ import annotations

import gc
import logging
import os
import sys
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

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

# Names a libvoikko build may use for a process-wide native library handle.
# Cleared before each candidate so a failed DLL cannot satisfy the next load.
_CACHED_LIBRARY_ATTRS = ("_library", "_lib", "_sharedLibrary", "_voikkoLibrary")

_dll_directories: list[object] = []


class _VoikkoResolution(NamedTuple):
    ok: bool
    detail: str
    dictionary: str | None
    library_dir: str | None


def _close_dll_directories() -> None:
    while _dll_directories:
        cookie = _dll_directories.pop()
        close = getattr(cookie, "close", None)
        if close is None:
            continue
        try:
            close()
        except Exception:
            logger.debug("closing Voikko DLL directory failed", exc_info=True)


def _clear_cached_library_handles(libvoikko: object) -> None:
    targets: list[object] = [libvoikko]
    for attr in ("Voikko", "VoikkoLibrary"):
        obj = getattr(libvoikko, attr, None)
        if obj is not None:
            targets.append(obj)
    for obj in targets:
        try:
            namespace = vars(obj)
        except TypeError:
            continue
        for name in _CACHED_LIBRARY_ATTRS:
            if name not in namespace:
                continue
            try:
                setattr(obj, name, None)
            except Exception:
                logger.debug("could not clear Voikko library handle %s", name, exc_info=True)


def _reset_voikko_loader(libvoikko: object) -> None:
    """Drop loader state left by a candidate that did not stay in use.

    ``setLibrarySearchPath`` and ``os.add_dll_directory`` both keep the last
    directory on the process. Windows then binds ``libvoikko-1.dll`` to that
    file on the next attempt, including after WinError 193. A cached handle
    does the same when the DLL loaded but ``Voikko`` init raised.
    """
    _close_dll_directories()
    _clear_cached_library_handles(libvoikko)
    voikko_cls = getattr(libvoikko, "Voikko", None)
    if voikko_cls is None:
        return
    try:
        voikko_cls.setLibrarySearchPath(None)
    except Exception:
        logger.debug("could not clear Voikko library search path", exc_info=True)
    try:
        namespace = vars(voikko_cls)
    except TypeError:
        return
    if "_sharedLibrarySearchPath" in namespace:
        try:
            voikko_cls._sharedLibrarySearchPath = None
        except Exception:
            logger.debug("could not clear _sharedLibrarySearchPath", exc_info=True)


def _activate_voikko_library(libvoikko: object, folder: Path) -> None:
    libvoikko.Voikko.setLibrarySearchPath(str(folder))
    if not hasattr(os, "add_dll_directory"):
        return
    try:
        cookie = os.add_dll_directory(str(folder))
    except OSError:
        logger.debug("add_dll_directory failed for %s", folder, exc_info=True)
        return
    _dll_directories.append(cookie)


def _release_failed_voikko_load() -> None:
    """Collect a failed ``Voikko`` so Windows can load the next DLL.

    The constructor's traceback keeps the instance and its ``CDLL`` alive.
    Until that cycle is collected, ``LoadLibrary`` returns the already mapped
    ``libvoikko-1.dll`` even when the next candidate has a different path.
    Call this only after the ``except`` clause has dropped the exception name.
    """
    gc.collect()


def _windows_voikko_candidates() -> list[Path]:
    """Directories that may hold ``libvoikko-1.dll``, most preferred first.

    The copy next to the executable (``runtime/voikko`` in the Windows build)
    comes before ``%LOCALAPPDATA%\\voikko``. A wrong-architecture DLL in the
    user profile must not shadow the bundled library.
    """
    candidates: list[Path] = []
    explicit = (os.environ.get("ANONYMIZER_VOIKKO_DIR") or "").strip()
    if explicit:
        candidates.append(Path(explicit))
    candidates.append(Path(sys.executable).resolve().parent / "voikko")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "voikko")
    return candidates


def _dictionary_for(folder: Path) -> str | None:
    """Dictionary root when this folder contains the ``5/`` data directory."""
    if (folder / "5").is_dir():
        return str(folder)
    return None


def _unavailable(message: str) -> _VoikkoResolution:
    return _VoikkoResolution(
        False,
        f"Voikko fi dictionary unavailable: {message}",
        None,
        None,
    )


@lru_cache(maxsize=1)
def _voikko_resolution() -> _VoikkoResolution:
    """Use the first Windows candidate whose Finnish dictionary actually loads."""
    import libvoikko  # type: ignore

    last_error = "no Windows Voikko library found"
    saw_dll = False
    for folder in _windows_voikko_candidates():
        dll = folder / "libvoikko-1.dll"
        if not dll.is_file():
            continue
        saw_dll = True
        _reset_voikko_loader(libvoikko)
        _activate_voikko_library(libvoikko, folder)
        dictionary = _dictionary_for(folder)
        try:
            # OSError covers WinError 193 (wrong DLL architecture).
            # VoikkoException covers a DLL that loads but cannot open fi.
            handle = libvoikko.Voikko("fi", dictionary)
        except Exception as exc:
            last_error = str(exc)
        else:
            try:
                handle.terminate()
            except Exception:
                logger.debug("Voikko terminate failed for %s", folder, exc_info=True)
            folder_s = str(folder)
            return _VoikkoResolution(
                True,
                f"libvoikko fi ok ({folder_s})",
                dictionary,
                folder_s,
            )
        _reset_voikko_loader(libvoikko)
        _release_failed_voikko_load()

    _reset_voikko_loader(libvoikko)
    if saw_dll:
        return _unavailable(last_error)

    # No DLL in the known directories: keep the previous default-search behavior.
    try:
        handle = libvoikko.Voikko("fi", None)
    except Exception as exc:
        message = str(exc)
    else:
        try:
            handle.terminate()
        except Exception:
            logger.debug("Voikko terminate failed for the default library", exc_info=True)
        return _VoikkoResolution(True, "libvoikko fi ok", None, None)
    _reset_voikko_loader(libvoikko)
    _release_failed_voikko_load()
    return _unavailable(message)


def _dictionary_path() -> str | None:
    """Point the Python binding at a known library and return a dictionary root.

    The root is the directory that contains ``5/mor-standard``. ``None`` lets
    libvoikko use its default search (Homebrew on macOS). On Windows the root
    is the first candidate whose DLL actually loads.
    """
    try:
        import libvoikko  # type: ignore
    except ImportError:
        return None

    if sys.platform == "win32":
        resolved = _voikko_resolution()
        return resolved.dictionary if resolved.ok else None

    explicit = (os.environ.get("ANONYMIZER_VOIKKO_DIR") or "").strip()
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
    if sys.platform == "win32":
        try:
            resolved = _voikko_resolution()
        except Exception as exc:  # pragma: no cover - depends on system dicts
            return False, f"Voikko fi dictionary unavailable: {exc}"
        return resolved.ok, resolved.detail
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
        if sys.platform == "win32":
            library_dir = _voikko_resolution().library_dir
            if library_dir:
                return True, f"kissa analyzes as a Finnish word ({library_dir})"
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
