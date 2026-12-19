"""Voikko given-name fallback and end-to-end placeholder sharing."""

from __future__ import annotations

import pytest

from anonymizer.anonymize.config import AnonymizerConfig
from anonymizer.anonymize.engine import DocumentAnonymizer
from anonymizer.anonymize.ner_meta import META_VOIKKO_ETUNIMI, get_meta
from anonymizer.anonymize import voikko_fi
from anonymizer.output.native import write_native_redacted

pytestmark = pytest.mark.skipif(
    not voikko_fi.voikko_available()[0],
    reason="libvoikko Finnish dictionary is not installed",
)


def _anonymize(text: str):
    cfg = AnonymizerConfig(mode="strict", lang="fi")
    cfg.apply_mode()
    return DocumentAnonymizer(cfg).anonymize_text(text, lang_flag="fi")


def test_inflected_names_share_one_placeholder() -> None:
    text = (
        "Sami Lindholm vastaa arkkitehtuurista. Kirje osoitettiin Samille. "
        "Sami Lindholmille ilmoitettiin heti. Samoin Samista riippumatta "
        "Asiakas ja Toimittaja jatkavat. Rooli on pääarkkitehti."
    )
    result = _anonymize(text)
    body = result.anonymized_text
    assert "Samoin" in body
    assert "Asiakas" in body
    assert "Toimittaja" in body
    assert "pääarkkitehti" in body
    for gone in ("Sami Lindholm", "Samille", "Sami Lindholmille", "Samista"):
        assert gone not in body
    assert "[PERSON_" in body
    assert "]ille" not in body
    assert "]ista" not in body
    people = [ph for ph in result.mapping if ph.startswith("[PERSON_")]
    assert people == ["[PERSON_1]"]
    assert result.mapping["[PERSON_1]"] == "Sami Lindholm"
    assert "Samille" in result.alias_surfaces["[PERSON_1]"]


def test_lone_given_name_is_kept_without_a_full_name() -> None:
    text = "Maija soitti eilen toimistoon ja sopi asian."
    result = _anonymize(text)
    assert "Maija" not in result.anonymized_text
    assert "[PERSON_1]" in result.anonymized_text
    kept = [
        hit
        for hit in result.hits
        if hit.entity_type == "PERSON" and hit.text == "Maija"
    ]
    assert kept
    assert get_meta(kept[0], META_VOIKKO_ETUNIMI) is True or kept[0].source.startswith(
        "spacy:fi"
    )


def test_ordinary_finnish_words_stay_visible() -> None:
    text = "Sopimus on voimassa. Samoin toimitaan huomenna."
    result = _anonymize(text)
    assert "Sopimus" in result.anonymized_text
    assert "Samoin" in result.anonymized_text
    assert "[PERSON_" not in result.anonymized_text


def test_native_docx_scrubs_inflected_alias_in_a_table(tmp_path) -> None:
    from docx import Document

    src = tmp_path / "in.docx"
    dest = tmp_path / "out.docx"
    document = Document()
    document.add_paragraph("Kirje toimitettiin Samille eilen.")
    table = document.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "Sami Lindholm, pääarkkitehti"
    document.save(src)

    stats = write_native_redacted(
        src,
        dest,
        {"[PERSON_1]": "Sami Lindholm"},
        redact_style="placeholder",
        extra_surfaces={"[PERSON_1]": ["Samille"]},
    )
    assert stats is not None
    out = Document(str(dest))
    paragraph = out.paragraphs[0].text
    cell = out.tables[0].cell(0, 0).text
    assert paragraph == "Kirje toimitettiin [PERSON_1] eilen."
    assert cell == "[PERSON_1], pääarkkitehti"
    assert "ille" not in paragraph
