"""Tests for stable EntityMap."""

from anonymizer.anonymize.mapping import EntityMap, normalize_entity_text


def test_normalize_collapses_whitespace_and_case():
    assert normalize_entity_text("  Jane   Doe ") == "jane doe"


def test_stable_placeholders_same_person():
    m = EntityMap()
    a = m.get_or_assign("PERSON", "Jane Doe")
    b = m.get_or_assign("PERSON", "jane  doe")
    c = m.get_or_assign("PERSON", "John Smith")
    assert a == "[PERSON_1]"
    assert b == "[PERSON_1]"
    assert c == "[PERSON_2]"
    assert m.reverse["[PERSON_1]"] == "Jane Doe"


def test_different_types_independent_counters():
    m = EntityMap()
    assert m.get_or_assign("PERSON", "Acme") == "[PERSON_1]"
    assert m.get_or_assign("ORG", "Acme") == "[ORG_1]"
    assert m.get_or_assign("EMAIL_ADDRESS", "a@b.com") == "[EMAIL_1]"


def test_case_variant_reuses_placeholder_and_keeps_exact_surface():
    m = EntityMap()
    first = m.get_or_assign("ORG", "Pohjolan Pilvipalvelut Oy")
    second = m.get_or_assign("ORG", "POHJOLAN PILVIPALVELUT OY")
    again = m.get_or_assign("ORG", "POHJOLAN PILVIPALVELUT OY")
    assert first == second == again == "[ORG_1]"
    assert m.reverse["[ORG_1]"] == "Pohjolan Pilvipalvelut Oy"
    assert m.extra_clears["[ORG_1]"] == ["POHJOLAN PILVIPALVELUT OY"]
    assert m.lookup("ORG", "pohjolan pilvipalvelut oy") == "[ORG_1]"


def test_bind_equivalent_keeps_case_variant_alias():
    m = EntityMap()
    ph = m.bind_equivalent(
        "ORG",
        "Etelä-Suomen Logistiikkaratkaisut Oy",
        ["ETELÄ-SUOMEN LOGISTIIKKARATKAISUT OY", "Etelä-Suomen Logistiikkaratkaisut Oy"],
    )
    assert ph == "[ORG_1]"
    assert m.extra_clears[ph] == ["ETELÄ-SUOMEN LOGISTIIKKARATKAISUT OY"]
    assert m.get_or_assign("ORG", "etelä-suomen logistiikkaratkaisut oy") == ph
    assert m.extra_clears[ph] == [
        "ETELÄ-SUOMEN LOGISTIIKKARATKAISUT OY",
        "etelä-suomen logistiikkaratkaisut oy",
    ]


def test_record_variant_false_does_not_attach_a_new_casing():
    m = EntityMap()
    m.get_or_assign("ORG", "Acme Oy")
    assert m.get_or_assign("ORG", "ACME OY", record_variant=False) == "[ORG_1]"
    assert m.extra_clears == {}


def test_plate_placeholder_uses_country_code():
    from anonymizer.anonymize.mapping import placeholder_label

    assert placeholder_label("FI_LICENSE_PLATE") == "PLATE_FI"
    assert placeholder_label("LICENSE_PLATE") == "PLATE"
    assert placeholder_label("SE_LICENSE_PLATE") == "PLATE_SE"
    m = EntityMap()
    assert m.get_or_assign("FI_LICENSE_PLATE", "ABC-123") == "[PLATE_FI_1]"
    assert m.get_or_assign("FI_LICENSE_PLATE", "XYZ-9") == "[PLATE_FI_2]"
    # Same plate surface → same id
    assert m.get_or_assign("FI_LICENSE_PLATE", "abc-123") == "[PLATE_FI_1]"
    assert m.get_or_assign("LICENSE_PLATE", "ABC-1234") == "[PLATE_1]"
