"""Document-local person clustering.

A confirmed multi-token PERSON span seeds one cluster. Other capitalized
tokens in the same document that lemmatize to that given name or surname
share its placeholder. Finnish lemmas come from Voikko (every preferred
BASEFORM). Other languages use the spaCy lemma plus a possessive strip.
Clusters never outlive the document, and there is no name list.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from presidio_analyzer import RecognizerResult

from anonymizer.anonymize.ner_meta import (
    META_GLINER_ALIAS,
    META_SINGLE_TOKEN,
    META_SOURCE,
    get_source,
    is_proposal,
    set_meta,
    set_proposal,
)

# Unicode letters, with an apostrophe or hyphen inside the token.
# ``_tokens`` keeps a token only when it starts with an uppercase letter,
# so ``José`` stays whole and ``sami`` is still ignored.
_TOKEN_RE = re.compile(
    r"(?<![^\W_])(?<!['\u2019-])"
    r"([^\W\d_](?:[^\W\d_]|['\u2019-])*)"
    r"(?![^\W_])(?!['\u2019-])"
)
_POSSESSIVE_RE = re.compile(r"(?:['\u2019]s|['\u2019])$", re.IGNORECASE)
_MIN_LETTERS = 3
PERSON_ALIAS_SCORE = 0.9
PERSON_ALIAS_PROPOSAL_SCORE = 0.55
# Same legal forms the company recognizer treats as a real organisation.
_LEGAL_FORM_RE = re.compile(
    r"(?i)\b(oyj|oy|abp|ab|ky|ltd|limited|inc|corp|llc|llp|gmbh|plc)\b"
)


@dataclass(frozen=True)
class PersonAliasBinding:
    """One person: canonical surface plus the other forms that share it."""

    primary: str
    aliases: list[str]


@dataclass(frozen=True)
class _Token:
    start: int
    end: int
    surface: str


@dataclass(frozen=True)
class _Resolved:
    canonical: str
    match: frozenset[str]


@dataclass
class _Window:
    start: int
    end: int
    tokens: list[_Token]
    inverted: bool


@dataclass
class _Cluster:
    given: tuple[str, ...]
    surname: str
    given_display: tuple[str, ...]
    surname_display: str
    surfaces: list[str] = field(default_factory=list)
    # True while every seed of this cluster came from a GLiNER hit.
    gliner_only: bool = False

    @property
    def key(self) -> tuple[tuple[str, ...], str]:
        return (self.given, self.surname)

    @property
    def display(self) -> str:
        return " ".join((*self.given_display, self.surname_display))

    def primary(self) -> str:
        target = self.display.casefold()
        for surface in self.surfaces:
            if surface.casefold() == target:
                return surface
        return self.display

    def add_surface(self, surface: str) -> None:
        if surface and surface not in self.surfaces:
            self.surfaces.append(surface)


def _letter_count(surface: str) -> int:
    return sum(1 for ch in surface if ch.isalpha())


def _strip_possessive(surface: str) -> str:
    return _POSSESSIVE_RE.sub("", surface).strip()


def _use_voikko(langs: list[str] | tuple[str, ...] | None) -> bool:
    if not langs or "fi" not in {lang.casefold() for lang in langs}:
        return False
    from anonymizer.anonymize import voikko_fi

    ok, _detail = voikko_fi.voikko_available()
    return bool(ok)


def _english_nlp():
    from anonymizer.anonymize.engine import _spacy_nlp

    try:
        return _spacy_nlp("en")
    except Exception:
        return None


def _resolve_surface(surface: str, *, use_voikko: bool, nlp) -> _Resolved | None:
    if _letter_count(surface) < _MIN_LETTERS:
        return None
    if use_voikko:
        from anonymizer.anonymize import voikko_fi

        canonical = voikko_fi.canonical_baseform(surface)
        match = voikko_fi.match_lemmas(surface)
        if canonical and match and _letter_count(canonical) >= _MIN_LETTERS:
            return _Resolved(canonical, frozenset(match))
    stripped = _strip_possessive(surface)
    if _letter_count(stripped) < _MIN_LETTERS:
        return None
    lemma = stripped
    if nlp is not None and not use_voikko:
        try:
            doc = nlp(stripped)
            tokens = [tok for tok in doc if not tok.is_space and not tok.is_punct]
            if len(tokens) == 1 and tokens[0].lemma_:
                raw = str(tokens[0].lemma_)
                if raw and raw != "-PRON-":
                    if stripped[:1].isupper() and raw == raw.casefold():
                        lemma = raw[:1].upper() + raw[1:]
                    else:
                        lemma = raw
        except Exception:
            lemma = stripped
    if _letter_count(lemma) < _MIN_LETTERS:
        return None
    return _Resolved(lemma, frozenset({lemma.casefold()}))


def _tokens(text: str) -> list[_Token]:
    found: list[_Token] = []
    for match in _TOKEN_RE.finditer(text):
        surface = match.group(1)
        if not surface[:1].isupper():
            continue
        found.append(_Token(match.start(1), match.end(1), surface))
    return found


def _gap(text: str, left: _Token, right: _Token) -> str:
    return text[left.end : right.start]


def _space_gap(gap: str) -> bool:
    return bool(gap) and all(ch in " \u00a0" for ch in gap)


def _comma_gap(gap: str) -> bool:
    if "\n" in gap or "\r" in gap:
        return False
    return gap.replace(" ", "").replace("\u00a0", "") == ","


def _windows(text: str, tokens: list[_Token]) -> list[_Window]:
    found: list[_Window] = []
    count = len(tokens)
    for length in (4, 3, 2, 1):
        if length > count:
            continue
        for index in range(count - length + 1):
            group = tokens[index : index + length]
            if any(not _space_gap(_gap(text, left, right)) for left, right in zip(group, group[1:])):
                continue
            found.append(_Window(group[0].start, group[-1].end, group, False))
    for index in range(count - 1):
        left, right = tokens[index], tokens[index + 1]
        if _comma_gap(_gap(text, left, right)):
            found.append(_Window(left.start, right.end, [left, right], True))
    found.sort(key=lambda window: (-len(window.tokens), window.start, window.end))
    return found


def _sentence_initial(text: str, start: int) -> bool:
    index = start - 1
    while index >= 0 and text[index] in " \t\u00a0\r":
        index -= 1
    if index < 0:
        return True
    return text[index] in ".!?\n"


def _demote_standalone(surface: str, text: str, start: int, *, use_voikko: bool) -> bool:
    """Sentence-initial common noun/adjective, not a Voikko given name.

    An inflected given name stays automatic: Voikko still calls it etunimi.
    The review queue is for a capitalized ordinary word (or a surname that
    the dictionary only knows as a noun or an adjective) at the start of a
    sentence.
    """
    if not use_voikko or not _sentence_initial(text, start):
        return False
    from anonymizer.anonymize import voikko_fi

    if voikko_fi.has_common_reading(surface) is not True:
        return False
    if voikko_fi.is_finnish_given_name(surface) is True:
        return False
    return True


def _resolve_window(
    window: _Window,
    *,
    use_voikko: bool,
    nlp,
    cache: dict[str, _Resolved | None],
) -> list[_Resolved] | None:
    resolved: list[_Resolved] = []
    for token in window.tokens:
        if _letter_count(token.surface) < _MIN_LETTERS:
            continue
        if token.surface not in cache:
            cache[token.surface] = _resolve_surface(
                token.surface, use_voikko=use_voikko, nlp=nlp
            )
        item = cache[token.surface]
        if item is None:
            return None
        resolved.append(item)
    if len(resolved) < (1 if len(window.tokens) == 1 else 2):
        return None
    return resolved


def _roles(
    resolved: list[_Resolved], inverted: bool
) -> tuple[list[_Resolved], _Resolved] | None:
    if len(resolved) < 2:
        return None
    if inverted:
        return resolved[1:], resolved[0]
    return resolved[:-1], resolved[-1]


def _cluster_from_roles(
    given: list[_Resolved], surname: _Resolved
) -> tuple[tuple[str, ...], str, tuple[str, ...], str]:
    return (
        tuple(part.canonical.casefold() for part in given),
        surname.canonical.casefold(),
        tuple(part.canonical for part in given),
        surname.canonical,
    )


def _auto_persons(results: list[RecognizerResult]) -> list[RecognizerResult]:
    people = [
        hit
        for hit in results
        if hit.entity_type == "PERSON" and not is_proposal(hit)
    ]
    people.sort(key=lambda hit: (hit.start, hit.end))
    return people


def _seed_clusters(
    text: str,
    results: list[RecognizerResult],
    *,
    use_voikko: bool,
    nlp,
    cache: dict[str, _Resolved | None],
) -> list[_Cluster]:
    clusters: list[_Cluster] = []
    by_key: dict[tuple[tuple[str, ...], str], _Cluster] = {}
    for hit in _auto_persons(results):
        inside = [
            token
            for token in _tokens(text)
            if token.start >= hit.start and token.end <= hit.end
        ]
        if len(inside) < 2:
            continue
        chosen: list[_Window] = []
        occupied: list[tuple[int, int]] = []
        for window in _windows(text, inside):
            if len(window.tokens) < 2:
                continue
            if window.start < hit.start or window.end > hit.end:
                continue
            if any(not (window.end <= start or window.start >= end) for start, end in occupied):
                continue
            chosen.append(window)
            occupied.append((window.start, window.end))
        for window in chosen:
            resolved = _resolve_window(
                window, use_voikko=use_voikko, nlp=nlp, cache=cache
            )
            if not resolved:
                continue
            roles = _roles(resolved, window.inverted)
            if roles is None:
                continue
            # A confirmed span can still be two ordinary nouns ("Last, First"
            # on a heading). Seed only when Voikko sees a real name token.
            # Surnames that Voikko files only as a noun still join, as long
            # as the other token is a given name or a surname.
            if use_voikko and not _has_strict_person_token(window.tokens):
                continue
            given, surname = roles
            given_key, surname_key, given_display, surname_display = _cluster_from_roles(
                given, surname
            )
            key = (given_key, surname_key)
            surface = text[window.start : window.end]
            from_gliner = get_source(hit) == "gliner"
            cluster = by_key.get(key)
            if cluster is None:
                cluster = _Cluster(
                    given=given_key,
                    surname=surname_key,
                    given_display=given_display,
                    surname_display=surname_display,
                    surfaces=[surface],
                    gliner_only=from_gliner,
                )
                by_key[key] = cluster
                clusters.append(cluster)
            else:
                if not from_gliner:
                    cluster.gliner_only = False
                cluster.add_surface(surface)
    return clusters


def _has_strict_person_token(tokens: list[_Token]) -> bool:
    from anonymizer.anonymize import voikko_fi

    for token in tokens:
        if voikko_fi.strict_person_reading(token.surface) is True:
            return True
    return False


def _matching_clusters(resolved: _Resolved, clusters: list[_Cluster]) -> list[_Cluster]:
    hits: list[_Cluster] = []
    for cluster in clusters:
        given_hit = bool(resolved.match & set(cluster.given))
        surname_hit = cluster.surname in resolved.match
        if given_hit or surname_hit:
            hits.append(cluster)
    return hits


def _overlap_kind(
    start: int,
    end: int,
    results: list[RecognizerResult],
    *,
    text: str | None = None,
    replace_weak_org: bool = False,
) -> str:
    exact = False
    for hit in results:
        if end <= hit.start or start >= hit.end:
            continue
        if hit.entity_type != "PERSON":
            # A review proposal (often a place tag on an inflected given name)
            # must not hide the name. A kept email, phone, or organization still
            # does, except a weak ORG that is only the person's own full name.
            if is_proposal(hit):
                continue
            if (
                replace_weak_org
                and text is not None
                and _weak_org_inside(hit, text, start, end)
            ):
                continue
            return "blocked"
        if hit.start == start and hit.end == end:
            exact = True
            continue
        if hit.start <= start and hit.end >= end:
            return "inside"
        if start <= hit.start and end >= hit.end:
            continue
        return "blocked"
    return "exact" if exact else "ok"


def _weak_org_inside(
    hit: RecognizerResult, text: str, start: int, end: int
) -> bool:
    """Neural or brand ORG sitting inside a confirmed full name.

    A legal-form company, a denylist hit, and a learned company stem stay.
    The organisation span has to be inside the name, not merely overlap it.
    """
    if hit.entity_type != "ORG":
        return False
    if hit.start < start or hit.end > end or hit.start == hit.end:
        return False
    surface = text[hit.start : hit.end]
    if _LEGAL_FORM_RE.search(surface):
        return False
    source = get_source(hit)
    if source.startswith("spacy:") or source.startswith("finbert:") or source == "gliner":
        return True
    return source == "pattern:BrandOrgRecognizer"


def _drop_covered(
    results: list[RecognizerResult],
    start: int,
    end: int,
    *,
    text: str | None = None,
    replace_weak_org: bool = False,
) -> list[RecognizerResult]:
    kept: list[RecognizerResult] = []
    for hit in results:
        overlaps = not (end <= hit.start or start >= hit.end)
        covered_person = (
            overlaps
            and hit.entity_type == "PERSON"
            and start <= hit.start
            and hit.end <= end
            and not (hit.start == start and hit.end == end)
        )
        # Drop a proposal of another type on this window so both are not applied.
        covered_proposal = overlaps and hit.entity_type != "PERSON" and is_proposal(hit)
        covered_weak_org = (
            replace_weak_org
            and text is not None
            and _weak_org_inside(hit, text, start, end)
        )
        if not covered_person and not covered_proposal and not covered_weak_org:
            kept.append(hit)
    return kept


def _make_span(
    start: int,
    end: int,
    *,
    single: bool,
    proposal: bool,
    gliner_alias: bool = False,
) -> RecognizerResult:
    span = RecognizerResult(
        entity_type="PERSON",
        start=start,
        end=end,
        score=PERSON_ALIAS_PROPOSAL_SCORE if proposal else PERSON_ALIAS_SCORE,
    )
    meta = {
        META_SOURCE: "person_alias",
        META_SINGLE_TOKEN: single,
    }
    if gliner_alias:
        # This span exists only because a GLiNER hit seeded the cluster.
        # It must not count as outside evidence for that hit.
        meta[META_GLINER_ALIAS] = True
    set_meta(span, **meta)
    if proposal:
        set_proposal(span, True)
    return span


def _mark_existing(hit: RecognizerResult, *, proposal: bool) -> None:
    if proposal:
        # A span that already cleared the proposal gate stays cleared.
        # Newly discovered standalone tokens are added by the caller.
        if not is_proposal(hit):
            return
        set_proposal(hit, True)
        hit.score = min(float(hit.score), PERSON_ALIAS_PROPOSAL_SCORE)
        return
    set_proposal(hit, False)
    if float(hit.score) < PERSON_ALIAS_SCORE:
        hit.score = PERSON_ALIAS_SCORE


def _range_consumed(start: int, end: int, consumed: list[tuple[int, int]]) -> bool:
    return any(left <= start and end <= right for left, right in consumed)


def propagate_person_aliases(
    text: str,
    results: list[RecognizerResult],
    *,
    langs: list[str] | tuple[str, ...] | None = None,
) -> list[RecognizerResult]:
    """Add PERSON spans for inflected forms of confirmed multi-token names."""
    if not text or not results:
        return results
    use_voikko = _use_voikko(langs)
    nlp = None if use_voikko else _english_nlp()
    cache: dict[str, _Resolved | None] = {}
    clusters = _seed_clusters(
        text, results, use_voikko=use_voikko, nlp=nlp, cache=cache
    )
    if not clusters:
        return results

    updated = list(results)
    consumed: list[tuple[int, int]] = []
    for window in _windows(text, _tokens(text)):
        if len(window.tokens) < 2:
            continue
        if _range_consumed(window.start, window.end, consumed):
            continue
        resolved = _resolve_window(
            window, use_voikko=use_voikko, nlp=nlp, cache=cache
        )
        if not resolved:
            continue
        roles = _roles(resolved, window.inverted)
        if roles is None:
            continue
        given, surname = roles
        given_key, surname_key, _given_display, _surname_display = _cluster_from_roles(
            given, surname
        )
        cluster = next(
            (item for item in clusters if item.key == (given_key, surname_key)),
            None,
        )
        if cluster is None:
            continue
        kind = _overlap_kind(
            window.start,
            window.end,
            updated,
            text=text,
            replace_weak_org=True,
        )
        if kind in {"blocked", "inside"}:
            continue
        updated = _drop_covered(
            updated,
            window.start,
            window.end,
            text=text,
            replace_weak_org=True,
        )
        surface = text[window.start : window.end]
        existing = next(
            (
                hit
                for hit in updated
                if hit.entity_type == "PERSON"
                and hit.start == window.start
                and hit.end == window.end
            ),
            None,
        )
        if existing is None:
            updated.append(
                _make_span(
                    window.start,
                    window.end,
                    single=False,
                    proposal=False,
                    gliner_alias=cluster.gliner_only,
                )
            )
        else:
            _mark_existing(existing, proposal=False)
        cluster.add_surface(surface)
        consumed.append((window.start, window.end))

    for window in _windows(text, _tokens(text)):
        if len(window.tokens) != 1:
            continue
        if _range_consumed(window.start, window.end, consumed):
            continue
        resolved_one = _resolve_window(
            window, use_voikko=use_voikko, nlp=nlp, cache=cache
        )
        if not resolved_one:
            continue
        hits = _matching_clusters(resolved_one[0], clusters)
        if len(hits) != 1:
            continue
        kind = _overlap_kind(window.start, window.end, updated)
        if kind in {"blocked", "inside"}:
            continue
        updated = _drop_covered(updated, window.start, window.end)
        surface = text[window.start : window.end]
        proposal = _demote_standalone(
            surface, text, window.start, use_voikko=use_voikko
        )
        existing = next(
            (
                hit
                for hit in updated
                if hit.entity_type == "PERSON"
                and hit.start == window.start
                and hit.end == window.end
            ),
            None,
        )
        if existing is None:
            updated.append(
                _make_span(
                    window.start,
                    window.end,
                    single=True,
                    proposal=proposal,
                    gliner_alias=hits[0].gliner_only,
                )
            )
        else:
            _mark_existing(existing, proposal=proposal)
        if not proposal:
            hits[0].add_surface(surface)
        consumed.append((window.start, window.end))

    updated.sort(key=lambda hit: (hit.start, -hit.end))
    return updated


def person_alias_bindings(
    text: str,
    results: list[RecognizerResult],
    *,
    langs: list[str] | tuple[str, ...] | None = None,
) -> list[PersonAliasBinding]:
    """Group auto PERSON surfaces that share a confirmed full name."""
    if not text or not results:
        return []
    use_voikko = _use_voikko(langs)
    nlp = None if use_voikko else _english_nlp()
    cache: dict[str, _Resolved | None] = {}
    clusters = _seed_clusters(
        text, results, use_voikko=use_voikko, nlp=nlp, cache=cache
    )
    if not clusters:
        return []
    for hit in _auto_persons(results):
        if any(ch.isspace() for ch in text[hit.start : hit.end].strip()):
            continue
        surface = text[hit.start : hit.end].strip()
        if surface not in cache:
            cache[surface] = _resolve_surface(surface, use_voikko=use_voikko, nlp=nlp)
        resolved = cache[surface]
        if resolved is None:
            continue
        hits = _matching_clusters(resolved, clusters)
        if len(hits) != 1:
            continue
        hits[0].add_surface(surface)
    bindings: list[PersonAliasBinding] = []
    for cluster in clusters:
        primary = cluster.primary()
        seen = {primary.casefold()}
        aliases: list[str] = []
        for surface in cluster.surfaces:
            key = surface.casefold()
            if key in seen:
                continue
            seen.add(key)
            aliases.append(surface)
        bindings.append(PersonAliasBinding(primary=primary, aliases=aliases))
    return bindings
