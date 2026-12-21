"""Collect cleartext surfaces to remove from native PDF/DOCX output."""

from __future__ import annotations

from dataclasses import dataclass

# Soft hyphen and other invisible format chars often present in PDF text layers.
_INVISIBLE_CHARS = (
    "\u00ad",  # soft hyphen
    "\u200b",  # zero-width space
    "\u200c",  # ZWNJ
    "\u200d",  # ZWJ
    "\ufeff",  # BOM / ZWNBSP
)


@dataclass(frozen=True)
class RedactSurface:
    """One unique cleartext string and its Markdown-side replacement tag."""

    clear: str
    placeholder: str  # e.g. [PERSON_1]


def surfaces_from_mapping(
    mapping: dict[str, str],
    extra: dict[str, list[str]] | None = None,
) -> list[RedactSurface]:
    """Build unique surfaces from placeholder→original map.

    Longest cleartext first so multi-word names are applied before substrings.
    Empty / whitespace-only originals are dropped. *extra* lists inflected
    forms that share a placeholder but are not the canonical original.
    Placeholders missing from *mapping* (dropped in review) are skipped.
    """
    seen: set[str] = set()
    items: list[RedactSurface] = []

    def add(placeholder: str, original: str) -> None:
        clear = (original or "").strip()
        if not clear or clear in seen:
            return
        seen.add(clear)
        items.append(RedactSurface(clear=clear, placeholder=placeholder))

    for placeholder, original in mapping.items():
        add(placeholder, original)
    for placeholder, clears in (extra or {}).items():
        if placeholder not in mapping:
            continue
        for original in clears:
            add(placeholder, original)
    items.sort(key=lambda s: (-len(s.clear), s.clear.casefold()))
    return items


def _strip_invisible(text: str) -> str:
    out = text
    for ch in _INVISIBLE_CHARS:
        if ch in out:
            out = out.replace(ch, "")
    return out


def _email_wrap_variants(text: str) -> list[str]:
    """PDF line-break forms of email addresses (TLD / domain / @ splits)."""
    if "@" not in text or "." not in text:
        return []
    out: list[str] = []
    # user@\nexample.com
    at = text.find("@")
    if at > 0:
        out.append(text[: at + 1] + "\n" + text[at + 1 :])
    # user@exam\nple.com — split once in the domain label before the last dot
    local, _, domain = text.partition("@")
    if domain and "." in domain:
        host, dot, tld = domain.rpartition(".")
        if host and tld:
            # Mid-host wrap: exam\nple.com
            if len(host) >= 4:
                mid = max(2, len(host) // 2)
                out.append(f"{local}@{host[:mid]}\n{host[mid:]}{dot}{tld}")
            # TLD wrap: example.f\ni  (common PDF soft-wrap)
            if len(tld) >= 2:
                out.append(f"{local}@{host}{dot}{tld[0]}\n{tld[1:]}")
                out.append(f"{local}@{host}{dot}{tld[:-1]}\n{tld[-1]}")
            # Truncated visible form (search still blacks the visible fragment)
            if len(tld) >= 2:
                out.append(f"{local}@{host}{dot}{tld[0]}")
    # local\n@domain
    if local and len(local) >= 3:
        out.append(f"{local}\n@{domain}")
    return out


def surface_search_variants(text: str) -> list[str]:
    """Variants worth searching in PDF/DOCX layout.

    Covers NBSP↔space, soft-hyphen / zero-width stripping, hyphenated line
    breaks (``Foo-\\nBar``), soft-wrap newlines at spaces, dehyphenated
    compounds (``FooBar`` from ``Foo-Bar``), and email PDF wraps
    (``user@domain.f\\ni``).
    """
    variants: list[str] = []
    seen: set[str] = set()

    def add(s: str) -> None:
        if s and s not in seen:
            seen.add(s)
            variants.append(s)

    add(text)

    stripped = _strip_invisible(text)
    add(stripped)
    if "\u00ad" in text:
        add(text.replace("\u00ad", "-"))
        add(text.replace("\u00ad", "-\n"))
        add(text.replace("\u00ad", ""))

    if "\u00a0" in text:
        add(text.replace("\u00a0", " "))
    if " " in text:
        add(text.replace(" ", "\u00a0"))

    collapsed = " ".join(stripped.split())
    add(collapsed)

    # Soft-wrap at spaces (PDF line breaks often become \\n in the text layer)
    if " " in collapsed:
        add(collapsed.replace(" ", "\n"))

    # Hyphenated line break + dehyphenated compound
    for base in (text, stripped, collapsed):
        if "-" not in base:
            continue
        add(base.replace("-", "-\n"))
        add(base.replace("-", ""))
        add(base.replace("-", "\u00ad"))

    for v in _email_wrap_variants(stripped):
        add(v)
    if collapsed != stripped:
        for v in _email_wrap_variants(collapsed):
            add(v)

    for v in _url_wrap_variants(stripped):
        add(v)

    return variants


def _url_wrap_variants(text: str) -> list[str]:
    """PDF soft-wrap forms of http(s) URLs (hyphen+newline mid-path)."""
    low = text.casefold()
    if not (low.startswith("http://") or low.startswith("https://") or low.startswith("www.")):
        return []
    out: list[str] = []
    # Trailing punctuation often glued in PDF extract
    for trimmed in (text, text.rstrip(".,;:!?)\"'")):
        if trimmed and trimmed != text:
            out.append(trimmed)
    # Soft hyphen wraps in long paths: Continuous-\nimprovement.aspx
    if "-" in text:
        out.append(text.replace("-", "-\n"))
        # Also split before a late path segment
        for sep in ("/", "-", "_"):
            idx = text.rfind(sep, 0, max(len(text) - 8, 1))
            if idx > 20:
                out.append(text[:idx] + "\n" + text[idx:])
                out.append(text[: idx + 1] + "\n" + text[idx + 1 :])
    return out


def is_bounded_word_form(form: str) -> bool:
    """True when *form* is one word that must not match inside a longer word.

    Emails, URLs, and numbers keep ordinary substring search. A name
    inflection (``Matti``, ``Matille``, ``José``) does not. Multi-word
    forms are not single words, because native PDF search relies on that.
    :func:`find_surface_spans` bounds their word-character edges instead.
    """
    if not form or any(ch.isspace() for ch in form):
        return False
    has_letter = False
    for ch in form:
        if ch.isalpha():
            has_letter = True
            continue
        if ch in "'\u2019-":
            continue
        return False
    return has_letter


def _binds_token_edge(ch: str) -> bool:
    """Letter, digit, apostrophe, or hyphen — the characters that glue a word."""
    return ch.isalpha() or ch.isdigit() or ch in "'\u2019-"


def _surface_edge_bounds(form: str) -> tuple[bool, bool]:
    """Whether the left and right edges of *form* must be token boundaries.

    A single word is bounded on both edges, or on neither (an email, a
    number). A multi-word surface is bounded only on an edge that is itself
    a word character, so ``ACME OY`` does not match inside ``ACME OYJ``
    while ``ACME OY.`` and ``(ACME OY)`` still match. A surface that already
    ends in punctuation is not bounded on that edge.
    """
    if not form:
        return False, False
    if is_bounded_word_form(form):
        return True, True
    if not any(ch.isspace() for ch in form):
        return False, False
    return _binds_token_edge(form[0]), _binds_token_edge(form[-1])


def span_is_token_bounded(text: str, start: int, end: int) -> bool:
    """True when ``text[start:end]`` is not touching a word character."""
    if start < 0 or end > len(text) or start >= end:
        return False
    if start > 0 and _binds_token_edge(text[start - 1]):
        return False
    if end < len(text) and _binds_token_edge(text[end]):
        return False
    return True


def span_matches_surface_edges(text: str, start: int, end: int, form: str) -> bool:
    """True when ``text[start:end]`` respects the token edges of *form*."""
    left, right = _surface_edge_bounds(form)
    if not left and not right:
        return True
    if left and right:
        return span_is_token_bounded(text, start, end)
    if start < 0 or end > len(text) or start >= end:
        return False
    if left and start > 0 and _binds_token_edge(text[start - 1]):
        return False
    if right and end < len(text) and _binds_token_edge(text[end]):
        return False
    return True


def find_surface_spans(text: str, form: str) -> list[tuple[int, int]]:
    """Non-overlapping matches of *form* in *text*.

    Word-like forms must sit on a token boundary. A multi-word form is
    bounded on each edge that is a word character, so ``ACME OY`` does not
    match inside ``ACME OYJ``. Punctuation-terminated edges stay substring
    matches, and punctuation next to a word-ended surface (``ACME OY.``,
    ``(ACME OY)``) still counts as a boundary.
    """
    if not form or not text:
        return []
    spans: list[tuple[int, int]] = []
    start = 0
    width = len(form)
    while True:
        found = text.find(form, start)
        if found < 0:
            break
        end = found + width
        if span_matches_surface_edges(text, found, end, form):
            spans.append((found, end))
            start = end
        else:
            start = found + 1
    return spans


def replace_surface_form(text: str, form: str, replacement: str) -> str:
    """Replace *form* in *text*, honouring token boundaries for words."""
    spans = find_surface_spans(text, form)
    if not spans:
        return text
    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        parts.append(text[cursor:start])
        parts.append(replacement)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def form_in_text(text: str, form: str, *, casefold: bool = False) -> bool:
    """True when *form* occurs in *text* under the same rules as replacement."""
    if not form or not text:
        return False
    if casefold:
        return bool(find_surface_spans(text.casefold(), form.casefold()))
    return bool(find_surface_spans(text, form))


def surface_appears_in_text(haystack: str, clear: str) -> bool:
    """True if *clear* (or a search variant) remains in extracted *haystack*."""
    if not clear or not haystack:
        return False
    # Also check repair-joined haystack so PDF ``.f\\ni`` residuals match ``.fi``
    try:
        from anonymizer.extract.text_repair import repair_text_artifacts

        corpora = (haystack, repair_text_artifacts(haystack))
    except Exception:  # noqa: BLE001
        corpora = (haystack,)
    for corpus in corpora:
        for variant in surface_search_variants(clear):
            if form_in_text(corpus, variant):
                return True
        norm_h = " ".join(corpus.split())
        if not norm_h:
            continue
        for variant in surface_search_variants(clear):
            norm_v = " ".join(variant.split())
            if norm_v and form_in_text(norm_h, norm_v):
                return True
    return False
