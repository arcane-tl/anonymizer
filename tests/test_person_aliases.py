"""Document-local person clusters, Finnish morphology, and the four guards."""

from __future__ import annotations

import pytest
from presidio_analyzer import RecognizerResult

from anonymizer.anonymize import voikko_fi
from anonymizer.anonymize.mapping import EntityMap
from anonymizer.anonymize.ner_meta import is_proposal, set_proposal, set_source
from anonymizer.anonymize.person_aliases import (
    person_alias_bindings,
    propagate_person_aliases,
)
from anonymizer.anonymize.surfaces import surfaces_from_mapping

pytestmark = pytest.mark.skipif(
    not voikko_fi.voikko_available()[0],
    reason="libvoikko Finnish dictionary is not installed",
)


def _person(text: str, surface: str, *, proposal: bool = False) -> RecognizerResult:
    start = text.index(surface)
    hit = RecognizerResult(
        entity_type="PERSON",
        start=start,
        end=start + len(surface),
        score=0.85,
    )
    if proposal:
        set_proposal(hit, True)
    return hit


def _exact(text: str, results: list[RecognizerResult], surface: str) -> list[RecognizerResult]:
    return [
        hit
        for hit in results
        if hit.entity_type == "PERSON" and text[hit.start : hit.end] == surface
    ]


def test_live_voikko_baseforms_keep_every_candidate() -> None:
    forms = voikko_fi.lemma_forms("Samille")
    assert forms is not None
    folded = {form.casefold() for form in forms}
    assert "sami" in folded
    assert "sam" in folded
    assert voikko_fi.canonical_baseform("Samille") == "Sami"
    assert voikko_fi.canonical_baseform("Lindholmiksi") == "Lindholm"
    assert voikko_fi.canonical_baseform("Virtaselta") == "Virtanen"
    assert voikko_fi.canonical_baseform("Lähteeltä") == "Lähde"
    assert voikko_fi.canonical_baseform("Matille") == "Matti"
    assert voikko_fi.canonical_baseform("Pekan") == "Pekka"
    assert voikko_fi.canonical_baseform("Heikiltä") == "Heikki"
    assert voikko_fi.canonical_baseform("Väinöltä") == "Väinö"
    samoin = {form.casefold() for form in (voikko_fi.lemma_forms("Samoin") or [])}
    assert "sami" not in samoin
    assert voikko_fi.is_finnish_given_name("Samille") is True
    assert voikko_fi.is_finnish_given_name("Lähteeltä") is False
    assert voikko_fi.is_finnish_given_name("Samoin") is False
    assert voikko_fi.has_common_reading("Lähteeltä") is True
    assert voikko_fi.has_common_reading("Samille") is False
    assert voikko_fi.has_common_reading("Matille") is True
    assert voikko_fi.has_common_reading("Koskinen") is True
    assert voikko_fi.strict_person_reading("Samille") is True
    assert voikko_fi.strict_person_reading("Lindholmiksi") is True
    assert voikko_fi.strict_person_reading("Lähteeltä") is False
    assert voikko_fi.strict_person_reading("Niemiseltä") is False
    assert voikko_fi.strict_person_reading("Samoin") is False


def test_inflected_forms_share_one_cluster_and_samoin_is_left() -> None:
    full = {
        "Sami Lindholm": [
            "Sami Lindholm",
            "Sami Lindholmin",
            "Sami Lindholmille",
            "Sami Lindholmiksi",
            "Sami Lindholmina",
            "Sami Lindholmilta",
            "Sami Lindholmilla",
            "Sami Lindholmia",
            "Sami Lindholmiin",
            "Sami Lindholmista",
            "Sami",
            "Samin",
            "Samille",
            "Samilta",
            "Samia",
            "Samilla",
            "Samiin",
            "Samina",
            "Samista",
        ],
        "Matti Virtanen": [
            "Matti Virtanen",
            "Matti Virtasen",
            "Matti Virtaseksi",
            "Matti Virtaselle",
            "Matti Virtaselta",
            "Matti Virtasena",
            "Matti Virtasta",
            "Matin",
            "Matille",
            "Matilta",
            "Mattia",
        ],
        "Pekka Korhonen": [
            "Pekka Korhonen",
            "Pekka Korhoselle",
            "Pekka Korhoseksi",
            "Pekka Korhosen",
            "Pekka Korhoselta",
            "Pekan",
            "Pekalle",
            "Pekalta",
            "Pekkaa",
        ],
        "Sanna Koskinen": [
            "Sanna Koskinen",
            "Sanna Koskisen",
            "Sanna Koskiselle",
            "Sanna Koskisena",
            "Sanna Koskiselta",
            "Sannan",
            "Sannalle",
            "Sannalta",
            "Sannaa",
        ],
        "Väinö Lähde": [
            "Väinö Lähde",
            "Väinö Lähteen",
            "Väinö Lähteelle",
            "Väinö Lähteeltä",
            "Väinö Lähteeksi",
            "Väinön",
            "Väinölle",
            "Väinöltä",
            "Väinöä",
            "Väinöstä",
        ],
        "Heikki Nieminen": [
            "Heikki Nieminen",
            "Heikki Niemisen",
            "Heikki Niemiselle",
            "Heikki Niemiseltä",
            "Heikin",
            "Heikille",
            "Heikiltä",
        ],
    }
    pieces = ["Samoin jatketaan ja Asiakas sekä Toimittaja pysyvät."]
    for forms in full.values():
        pieces.extend(forms)
    text = " / ".join(pieces)
    seeds = [_person(text, name) for name in full]
    results = propagate_person_aliases(text, seeds, langs=["fi"])
    for name, forms in full.items():
        for form in forms:
            hits = _exact(text, results, form)
            assert hits, form
            assert all(not is_proposal(hit) for hit in hits), form
    samoin_at = text.index("Samoin")
    assert not any(
        hit.entity_type == "PERSON" and hit.start <= samoin_at < hit.end for hit in results
    )
    assert text.index("Asiakas") and text.index("Toimittaja")
    bindings = {item.primary: item.aliases for item in person_alias_bindings(text, results, langs=["fi"])}
    assert set(bindings) == set(full)
    for name, forms in full.items():
        alias_fold = {alias.casefold() for alias in bindings[name]}
        for form in forms:
            if form.casefold() == name.casefold():
                continue
            assert form.casefold() in alias_fold, form


def test_lowercase_and_short_tokens_are_not_linked() -> None:
    text = "Sami Lindholm kirjoitti. sami vastasi ja Sa Lindholm jäi pois."
    results = propagate_person_aliases(text, [_person(text, "Sami Lindholm")], langs=["fi"])
    surfaces = {text[hit.start : hit.end] for hit in results if hit.entity_type == "PERSON"}
    assert "sami" not in surfaces
    assert "Sa" not in surfaces


def test_sentence_initial_common_noun_surname_is_a_proposal() -> None:
    text = "Väinö Lähde hyväksyi kuvauksen. Lähde oli paikalla. Kysyttiin myös Lähteeltä."
    results = propagate_person_aliases(text, [_person(text, "Väinö Lähde")], langs=["fi"])
    standalone = _exact(text, results, "Lähde")
    assert len(standalone) == 1
    assert is_proposal(standalone[0])
    inflected = _exact(text, results, "Lähteeltä")
    assert len(inflected) == 1
    assert not is_proposal(inflected[0])


def test_sentence_initial_given_name_stays_automatic() -> None:
    text = "Matti Virtanen vastaa. Matin tehtävä alkaa huomenna. Soitto Matille."
    results = propagate_person_aliases(text, [_person(text, "Matti Virtanen")], langs=["fi"])
    for surface in ("Matin", "Matille"):
        hits = _exact(text, results, surface)
        assert len(hits) == 1
        assert not is_proposal(hits[0])


def test_shared_first_name_is_not_merged() -> None:
    text = "Sami Lindholm ja Sami Virtanen saapuivat. Samille soitettiin illalla."
    seeds = [_person(text, "Sami Lindholm"), _person(text, "Sami Virtanen")]
    results = propagate_person_aliases(text, seeds, langs=["fi"])
    assert not any(text[hit.start : hit.end] == "Samille" for hit in results)
    bindings = person_alias_bindings(text, results, langs=["fi"])
    assert {item.primary for item in bindings} == {"Sami Lindholm", "Sami Virtanen"}
    assert all("Samille" not in item.aliases for item in bindings)


def test_two_given_name_lemmas_stay_apart() -> None:
    text = "Sami Lindholm tapasi Sam Virtasen. Samille jätettiin viesti."
    seeds = [_person(text, "Sami Lindholm"), _person(text, "Sam Virtasen")]
    results = propagate_person_aliases(text, seeds, langs=["fi"])
    assert not any(text[hit.start : hit.end] == "Samille" for hit in results)


def test_proposal_span_does_not_seed_a_cluster() -> None:
    text = "Sami Lindholm saapui. Samille soitettiin."
    results = propagate_person_aliases(
        text,
        [_person(text, "Sami Lindholm", proposal=True)],
        langs=["fi"],
    )
    assert not any(text[hit.start : hit.end] == "Samille" for hit in results)


def test_extra_clears_follow_the_shared_placeholder() -> None:
    text = "Sami Lindholm vastaa. Kirje meni Samille ja Sami Lindholmille."
    results = propagate_person_aliases(text, [_person(text, "Sami Lindholm")], langs=["fi"])
    auto = [hit for hit in results if not is_proposal(hit)]
    emap = EntityMap()
    for binding in person_alias_bindings(text, auto, langs=["fi"]):
        emap.bind_equivalent("PERSON", binding.primary, binding.aliases)
    assert len(emap.reverse) == 1
    placeholder, primary = next(iter(emap.reverse.items()))
    assert primary == "Sami Lindholm"
    clears = set(emap.extra_clears[placeholder])
    assert "Samille" in clears
    assert "Sami Lindholmille" in clears
    surfaces = surfaces_from_mapping(emap.reverse, extra=emap.extra_clears)
    assert [item.clear for item in surfaces][:2] == sorted(
        [item.clear for item in surfaces], key=len, reverse=True
    )[:2]
    dropped = surfaces_from_mapping({}, extra=emap.extra_clears)
    assert dropped == []


def test_proposal_place_tag_does_not_hide_an_inflected_name() -> None:
    text = (
        "Väinö Lähde hyväksyi kuvauksen. Osapuolet voivat sopia, että "
        "Väinöstä riippumaton asiantuntija tarkistaa sen."
    )
    start = text.index("Väinöstä")
    place = RecognizerResult(
        entity_type="LOCATION",
        start=start,
        end=start + len("Väinöstä"),
        score=0.6,
    )
    set_proposal(place, True)
    results = propagate_person_aliases(
        text, [_person(text, "Väinö Lähde"), place], langs=["fi"]
    )
    hits = _exact(text, results, "Väinöstä")
    assert len(hits) == 1
    assert not is_proposal(hits[0])
    assert not any(
        hit.entity_type == "LOCATION" and hit.start == start for hit in results
    )


@pytest.mark.parametrize(
    "source",
    ["pattern:BrandOrgRecognizer", "spacy:fi"],
)
def test_full_name_alias_replaces_a_weak_org(source: str) -> None:
    """Genitive 'Väinö Lähteen' is a person, even if a weak ORG landed on it.

    spaCy calls the surname a noun, so the PERSON gate drops the span and
    the title-case heuristic keeps it as an organisation. The confirmed
    full name still owns that span.
    """
    text = (
        "Tietoturva-arkkitehtuurista vastaa Väinö Lähde. "
        "Ratkaisut perustuvat Väinö Lähteen hyväksymän kuvauksen periaatteisiin."
    )
    start = text.index("Väinö Lähteen")
    org = RecognizerResult(
        entity_type="ORG",
        start=start,
        end=start + len("Väinö Lähteen"),
        score=0.72,
    )
    set_source(org, source)
    results = propagate_person_aliases(
        text, [_person(text, "Väinö Lähde"), org], langs=["fi"]
    )
    hits = _exact(text, results, "Väinö Lähteen")
    assert len(hits) == 1
    assert not is_proposal(hits[0])
    assert not any(
        hit.entity_type == "ORG" and hit.start == start for hit in results
    )
    bindings = person_alias_bindings(text, results, langs=["fi"])
    assert any(
        binding.primary == "Väinö Lähde" and "Väinö Lähteen" in binding.aliases
        for binding in bindings
    )


def test_longer_org_and_denylist_still_block_the_name() -> None:
    text = "Väinö Lähde sopi asiasta. Väinö Lähteen Konsultointi jatkaa työtä."
    start = text.index("Väinö Lähteen Konsultointi")
    org = RecognizerResult(
        entity_type="ORG",
        start=start,
        end=start + len("Väinö Lähteen Konsultointi"),
        score=0.72,
    )
    set_source(org, "pattern:BrandOrgRecognizer")
    results = propagate_person_aliases(
        text, [_person(text, "Väinö Lähde"), org], langs=["fi"]
    )
    assert not _exact(text, results, "Väinö Lähteen")
    assert any(hit.entity_type == "ORG" and hit.start == start for hit in results)

    text2 = "Väinö Lähde vastaa. Väinö Lähteen hyväksyi sen."
    start2 = text2.index("Väinö Lähteen")
    denied = RecognizerResult(
        entity_type="ORG",
        start=start2,
        end=start2 + len("Väinö Lähteen"),
        score=1.0,
    )
    set_source(denied, "denylist")
    results2 = propagate_person_aliases(
        text2, [_person(text2, "Väinö Lähde"), denied], langs=["fi"]
    )
    assert not _exact(text2, results2, "Väinö Lähteen")
    assert any(hit.entity_type == "ORG" and hit.start == start2 for hit in results2)


def test_kept_email_still_blocks_the_alias() -> None:
    text = "Sami Lindholm kirjoitti. Samille saapui vastaus."
    start = text.index("Samille")
    email = RecognizerResult(
        entity_type="EMAIL_ADDRESS",
        start=start,
        end=start + len("Samille"),
        score=0.95,
    )
    results = propagate_person_aliases(
        text, [_person(text, "Sami Lindholm"), email], langs=["fi"]
    )
    assert not _exact(text, results, "Samille")
    assert any(hit.entity_type == "EMAIL_ADDRESS" and hit.start == start for hit in results)


def test_two_common_nouns_do_not_seed_or_match() -> None:
    from anonymizer.anonymize.recognizers.person_name import find_person_names

    heading = "LIITE 1: YHTEYSHENKILÖT, ROOLIT JA POLKU"
    assert find_person_names(heading) == []
    assert any("Korhonen" in hit[2] for hit in find_person_names("Nimi: Korhonen, Maija"))
    assert any("Väinö" in hit[2] for hit in find_person_names("Lähde, Väinö"))
    assert any("Heikki" in hit[2] for hit in find_person_names("Nieminen, Heikki"))
    # No analysis for a foreign token: do not reject the pair.
    foreign = find_person_names("Smith, John")
    assert any("Smith" in hit[2] and "John" in hit[2] for hit in foreign), foreign

    text = "YHTEYSHENKILÖT, ROOLIT on otsikko. Rooli sopimuksessa säilyy."
    results = propagate_person_aliases(
        text, [_person(text, "YHTEYSHENKILÖT, ROOLIT")], langs=["fi"]
    )
    role_at = text.index("Rooli sopimuksessa")
    assert not any(
        hit.entity_type == "PERSON" and hit.start == role_at for hit in results
    )


def test_english_possessive_links_without_voikko(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voikko_fi, "voikko_available", lambda: (False, "off"))
    text = "Jane Smith signed the copy. Jane's notes stayed in the file."
    results = propagate_person_aliases(text, [_person(text, "Jane Smith")], langs=["en"])
    hits = [
        hit
        for hit in results
        if hit.entity_type == "PERSON" and text[hit.start : hit.end] == "Jane's"
    ]
    assert len(hits) == 1
    assert not is_proposal(hits[0])
    bindings = person_alias_bindings(text, results, langs=["en"])
    assert bindings[0].primary == "Jane Smith"
    assert "Jane's" in bindings[0].aliases


def test_accented_name_token_stays_whole() -> None:
    from anonymizer.anonymize.person_aliases import _tokens

    surfaces = [token.surface for token in _tokens("José García signed the copy.")]
    assert "José" in surfaces
    assert "García" in surfaces
    assert "Jos" not in surfaces


def test_legal_form_span_is_not_replaced_by_a_person_alias() -> None:
    text = "Väinö Lähde perusti Väinö Lähde Oy ja jatkaa työtä."
    start = text.index("Väinö Lähde Oy")
    org = RecognizerResult(
        entity_type="ORG",
        start=start,
        end=start + len("Väinö Lähde Oy"),
        score=0.8,
    )
    set_source(org, "spacy:fi")
    results = propagate_person_aliases(
        text, [_person(text, "Väinö Lähde"), org], langs=["fi"]
    )
    assert any(hit.entity_type == "ORG" and hit.start == start for hit in results)
    oy_at = text.index("Oy")
    assert not any(
        hit.entity_type == "PERSON" and hit.start <= oy_at < hit.end for hit in results
    )


def test_org_stem_span_is_not_replaced_by_a_person_alias() -> None:
    text = "Väinö Lähde vastaa. Väinö Lähteen hyväksyi sen."
    start = text.index("Väinö Lähteen")
    org = RecognizerResult(
        entity_type="ORG",
        start=start,
        end=start + len("Väinö Lähteen"),
        score=0.8,
    )
    set_source(org, "org_stem")
    results = propagate_person_aliases(
        text, [_person(text, "Väinö Lähde"), org], langs=["fi"]
    )
    assert not _exact(text, results, "Väinö Lähteen")
    assert any(hit.entity_type == "ORG" and hit.start == start for hit in results)


def test_confirmed_surname_is_not_downgraded_to_a_proposal() -> None:
    text = "Väinö Lähde hyväksyi kuvauksen. Lähde oli paikalla."
    start = text.index("Lähde oli")
    confirmed = RecognizerResult(
        entity_type="PERSON",
        start=start,
        end=start + len("Lähde"),
        score=0.95,
    )
    set_source(confirmed, "spacy:fi")
    results = propagate_person_aliases(
        text, [_person(text, "Väinö Lähde"), confirmed], langs=["fi"]
    )
    hits = [
        hit
        for hit in results
        if hit.start == start and text[hit.start : hit.end] == "Lähde"
    ]
    assert len(hits) == 1
    assert not is_proposal(hits[0])
    assert hits[0].score >= 0.9
