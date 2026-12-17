"""Presidio floor and Finnish structural recognizers still construct and hit."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_presidio_floor_in_pyproject() -> None:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "presidio-analyzer>=2.2.366" in text
    assert "presidio-anonymizer>=2.2.366" in text


def _span(text: str, hit) -> str:
    return text[hit.start : hit.end]


def test_finnish_structural_recognizers_still_hit() -> None:
    from anonymizer.anonymize.recognizers.fi_business_id import FiBusinessIdRecognizer
    from anonymizer.anonymize.recognizers.fi_hetu import FiHetuRecognizer
    from anonymizer.anonymize.recognizers.fi_phone import FiPhoneRecognizer
    from anonymizer.anonymize.recognizers.fi_plate import FiPlateRecognizer
    from anonymizer.anonymize.recognizers.fi_postal import FiPostalCodeRecognizer
    from anonymizer.anonymize.recognizers.fi_vat import FiVatRecognizer
    from anonymizer.anonymize.recognizers.vin import VehicleVinRecognizer

    cases = [
        (FiHetuRecognizer, ["FI_HETU"], "Henkilötunnus: 131052-308T.", "131052-308T"),
        (FiBusinessIdRecognizer, ["FI_BUSINESS_ID"], "Y-tunnus 0737546-2.", "0737546-2"),
        (FiVatRecognizer, ["FI_VAT"], "ALV-numero FI07375462.", "FI07375462"),
        (
            FiPhoneRecognizer,
            ["PHONE_NUMBER"],
            "Puhelin +358 50 987 6543.",
            "+358 50 987 6543",
        ),
        (FiPlateRecognizer, ["FI_LICENSE_PLATE"], "Rekisterinumero ABC-123.", "ABC-123"),
        (FiPostalCodeRecognizer, ["FI_POSTAL_CODE"], "Postinumero: 00100 Helsinki", "00100"),
        (
            VehicleVinRecognizer,
            ["VEHICLE_VIN"],
            "Valmistenumero VF7YGCPAU12W11969.",
            "VF7YGCPAU12W11969",
        ),
    ]
    for cls, entities, text, surface in cases:
        rec = cls()
        rec.load()
        hits = rec.analyze(text, entities=entities)
        spans = [_span(text, hit) for hit in hits]
        folded = [span.replace(" ", "") for span in spans]
        assert any(
            surface == span or surface.replace(" ", "") == span.replace(" ", "")
            for span in spans
        ), f"{cls.__name__} spans {spans} / {folded} did not include {surface}"
