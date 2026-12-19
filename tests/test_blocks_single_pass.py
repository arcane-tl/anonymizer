"""Single-pass block anonymization: offsets + shared placeholders."""

from anonymizer.anonymize.config import AnonymizerConfig
from anonymizer.anonymize.engine import (
    DocumentAnonymizer,
    _block_ranges,
    _project_results_to_block,
)
from presidio_analyzer import RecognizerResult


def test_block_ranges_with_separator():
    blocks = ["aaa", "bb", "c"]
    ranges = _block_ranges(blocks, sep="\n\n")
    joined = "\n\n".join(blocks)
    assert ranges == [(0, 3), (5, 7), (9, 10)]
    for block, (s, e) in zip(blocks, ranges, strict=True):
        assert joined[s:e] == block


def test_project_results_to_block():
    # joined: "Hello Alice\n\nMeet Alice again"
    # Alice at 6-11 and 17-22
    results = [
        RecognizerResult(entity_type="PERSON", start=6, end=11, score=0.9),
        RecognizerResult(entity_type="PERSON", start=17, end=22, score=0.9),
    ]
    b0 = _project_results_to_block(results, 0, 11)
    assert len(b0) == 1
    assert b0[0].start == 6 and b0[0].end == 11
    b1 = _project_results_to_block(results, 13, 28)
    assert len(b1) == 1
    assert b1[0].start == 4 and b1[0].end == 9  # 17-13=4


def test_shared_placeholders_across_blocks():
    blocks = [
        "Contact Alice Example at office.",
        "Alice Example signed the form.",
        "No names here.",
    ]
    anon = DocumentAnonymizer(AnonymizerConfig(lang="en"))
    out_blocks, result = anon.anonymize_blocks(blocks, lang_flag="en")
    # Same person surface → same placeholder id in both blocks
    assert "Alice Example" not in "\n".join(out_blocks)
    # Both blocks should share PERSON_1 if NER/heuristic found the name
    if "[PERSON_1]" in out_blocks[0]:
        assert "[PERSON_1]" in out_blocks[1]
    assert result.language.nlp_passes == ["en"]


def test_known_surfaces_applied_on_later_blocks():
    """Signer name found once must still redact on later signature pages."""
    from anonymizer.anonymize.engine import apply_known_surfaces
    from anonymizer.anonymize.mapping import EntityMap

    em = EntityMap()
    em.get_or_assign("PERSON", "JOHN MICHAEL SMITH")
    later = "Identification\n\nJOHN MICHAEL SMITH\n2025-05-30"
    out = apply_known_surfaces(later, em, style="placeholder")
    assert "JOHN MICHAEL SMITH" not in out
    assert "[PERSON_1]" in out

    # End-to-end: first block teaches the map; trailing block has no NER hit
    blocks = [
        "Signer: JOHN MICHAEL SMITH signed today.",
        "Boilerplate with no name.",
        "JOHN MICHAEL SMITH",
    ]
    out_blocks, _result = DocumentAnonymizer(
        AnonymizerConfig(lang="en", mode="strict")
    ).anonymize_blocks(blocks, lang_flag="en")
    joined = "\n".join(out_blocks)
    assert "JOHN MICHAEL SMITH" not in joined


def test_multiline_signer_name_known_surfaces():
    """``MIKAEL\\nKORHONEN`` must redact when map has ``MIKAEL KORHONEN``."""
    from anonymizer.anonymize.engine import apply_known_surfaces
    from anonymizer.anonymize.mapping import EntityMap

    em = EntityMap()
    em.get_or_assign("PERSON", "ANTTI PEKKA")
    em.get_or_assign("PERSON", "MIKAEL KORHONEN")
    text = "ANTTI PEKKA MIKAEL\nKORHONEN\nJOHN MICHAEL SMITH"
    em.get_or_assign("PERSON", "JOHN MICHAEL SMITH")
    out = apply_known_surfaces(text, em, style="placeholder")
    assert "ANTTI" not in out
    assert "MIKAEL" not in out
    assert "KORHONEN" not in out
    assert "JOHN MICHAEL SMITH" not in out


def test_split_block_middle_name_token():
    """Name tokens split across blocks must not leave a middle given name."""
    from anonymizer.anonymize.engine import apply_known_surfaces
    from anonymizer.anonymize.mapping import EntityMap

    em = EntityMap()
    em.get_or_assign("PERSON", "ANTTI PEKKA")
    em.get_or_assign("PERSON", "MIKAEL KORHONEN")
    # Simulate after first block already replaced the leading tokens
    block_a = "[PERSON_1] MIKAEL"
    block_b = "KORHONEN"
    out_a = apply_known_surfaces(block_a, em, style="placeholder")
    out_b = apply_known_surfaces(block_b, em, style="placeholder")
    assert "MIKAEL" not in out_a
    assert "KORHONEN" not in out_b


def test_short_person_alias_does_not_eat_a_longer_word():
    """Inflected aliases stay on a token boundary."""
    from anonymizer.anonymize.engine import apply_known_surfaces
    from anonymizer.anonymize.mapping import EntityMap

    em = EntityMap()
    em.bind_equivalent("PERSON", "Matti Virtanen", ["Matti", "Matin", "Matille"])
    text = (
        "Matti Virtanen ja Matin sopimus. Mattila Oy voittaa. "
        "Palaveri on Matinkylässä. Matille soitettiin."
    )
    out = apply_known_surfaces(text, em, style="placeholder")
    assert "Mattila Oy" in out
    assert "Matinkylässä" in out
    assert "[PERSON_1]la" not in out
    assert "[PERSON_1]kylässä" not in out
    assert "Matti Virtanen" not in out
    assert "Matin sopimus" not in out
    assert "Matille" not in out
    assert out.count("[PERSON_1]") >= 3


def test_postinumero_city_line_fully_redacted():
    blocks = [
        "Nimi:\nAlice Example",
        "Osoite:\nTestikatu 1",
        "Postinumero ja Toimipaikka:\n02330 ESPOO",
        "Postinumero ja Toimipaikka:\n05840 HYVINKÄÄ",
    ]
    out_blocks, result = DocumentAnonymizer(
        AnonymizerConfig(lang="fi", mode="strict")
    ).anonymize_blocks(blocks, lang_flag="fi")
    joined = "\n".join(out_blocks)
    assert "ESPOO" not in joined
    assert "HYVINKÄÄ" not in joined
    assert "02330" not in joined
    assert "05840" not in joined
    assert any(k.startswith("[CITY") for k in result.mapping)
    assert any(k.startswith("[POSTAL") for k in result.mapping)
