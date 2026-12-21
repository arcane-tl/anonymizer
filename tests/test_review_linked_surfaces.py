"""Review keeps every linked surface, not only the canonical string.

Person inflections, first-name-only forms, and org short forms that share a
placeholder must be highlighted, counted, and redacted together. Turning a
finding off puts all of those surfaces back, in Markdown and in the native
DOCX/PDF surface list.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from anonymizer.anonymize.config import AnonymizerConfig
from anonymizer.anonymize.engine import (
    DocumentAnonymizer,
    _alias_surfaces_for_result,
    _assign_proposal_placeholders,
    apply_known_surfaces,
    apply_stable_placeholders,
)
from anonymizer.anonymize.mapping import EntityMap
from anonymizer.anonymize.review import (
    ReviewSession,
    linked_surfaces,
)
from anonymizer.anonymize.surfaces import (
    find_surface_spans,
    form_in_text,
    replace_surface_form,
    surfaces_from_mapping,
)
from anonymizer.cli import _preprocess_argv, app
from anonymizer.extract import extract_document
from anonymizer.gui.review_window import (
    finding_highlight_spans,
    finding_matches_query,
    text_offset_to_tk_index,
)
from anonymizer.models import AnonymizeResult, BlockKind, LanguageDecision
from anonymizer.output.native import write_native_redacted

REPO = Path(__file__).resolve().parents[1]
FI_SAMPLE = REPO / "samples" / "fi" / "palvelusopimus_suomenkieliset_nimet_testi.docx"
_PERSON_TAG = re.compile(r"\[PERSON_\d+\]")

runner = CliRunner()


def _invoke(args: list[str]):
    rewritten = _preprocess_argv(["anonymize", *args])
    assert rewritten is not None
    return runner.invoke(app, rewritten[1:])


def _session(blocks: list[str], mapping: dict[str, str], aliases: dict[str, list[str]]):
    return ReviewSession.from_mapping(blocks, mapping, alias_surfaces=aliases)


def _person_findings(session: ReviewSession):
    return [f for f in session.findings if f.type_label == "PERSON"]


def _covered(text: str, form: str, spans: list[tuple[int, int]]) -> bool:
    hits = find_surface_spans(text, form)
    if not hits:
        return False
    return all(any(s <= start and end <= e for s, e in spans) for start, end in hits)


def _docx_corpus(path: Path) -> str:
    from docx import Document

    document = Document(str(path))
    parts = [p.text for p in document.paragraphs]

    def walk(table) -> None:
        for row in table.rows:
            for cell in row.cells:
                parts.append(cell.text)
                for nested in cell.tables:
                    walk(nested)

    for table in document.tables:
        walk(table)
    for section in document.sections:
        for part in (
            section.header,
            section.footer,
            section.first_page_header,
            section.first_page_footer,
            section.even_page_header,
            section.even_page_footer,
        ):
            if part is None:
                continue
            parts.extend(p.text for p in part.paragraphs)
            for table in part.tables:
                walk(table)
    return "\n".join(parts)


def _assert_forms_absent(text: str, forms: list[str]) -> None:
    leaked = [form for form in forms if form_in_text(text, form)]
    assert leaked == []


def _assert_forms_present(text: str, forms: list[str]) -> None:
    missing = [form for form in forms if not form_in_text(text, form)]
    assert missing == []


@pytest.fixture(scope="module")
def fi_names():
    doc = extract_document(FI_SAMPLE)
    blocks = [b.text for b in doc.blocks]
    cfg = AnonymizerConfig(mode="strict", lang="fi")
    cfg.apply_mode()
    engine_blocks, result = DocumentAnonymizer(cfg).anonymize_blocks(
        blocks, lang_flag="fi"
    )
    return {
        "doc": doc,
        "blocks": blocks,
        "engine_blocks": engine_blocks,
        "result": result,
    }


def test_from_mapping_without_aliases_stays_one_surface():
    blocks = ["Sami Lindholm ja Samille."]
    session = ReviewSession.from_mapping(blocks, {"[PERSON_1]": "Sami Lindholm"})
    assert session.get("[PERSON_1]").aliases == []
    anon, _mapping = session.apply()
    assert "Sami Lindholm" not in anon[0]
    assert "Samille" in anon[0]


def test_alias_selection_reenables_the_same_finding():
    blocks = ["Kirje Samille ja Sami Lindholm. Sekä Maija Korhonen."]
    session = _session(
        blocks,
        {"[PERSON_1]": "Sami Lindholm"},
        {"[PERSON_1]": ["Samille", "Sami"]},
    )
    session.set_enabled("[PERSON_1]", False)
    again = session.add_redaction("Samille", "PERSON")
    assert again.placeholder == "[PERSON_1]"
    assert again.enabled is True
    assert again.original == "Sami Lindholm"
    assert session.summary_counts()["user_added"] == 0

    added = session.add_redaction("Maija Korhonen", "PERSON")
    assert added.placeholder == "[PERSON_2]"
    assert added.source == "user"
    anon, active = session.apply()
    assert "Samille" not in anon[0]
    assert "Sami Lindholm" not in anon[0]
    assert "Maija Korhonen" not in anon[0]
    assert active["[PERSON_2]"] == "Maija Korhonen"


def test_review_token_boundary_and_toggle_roundtrip(tmp_path: Path):
    text = (
        "Matti Virtanen ja Matin sopimus. Mattila Oy voittaa. "
        "Palaveri on Matinkylässä. Matille soitettiin. "
        "Oy Demofirma Ab (myöhemmin Demofirma) vastaa."
    )
    blocks = [text]
    mapping = {
        "[PERSON_1]": "Matti Virtanen",
        "[ORG_1]": "Oy Demofirma Ab",
    }
    aliases = {
        "[PERSON_1]": ["Matille", "Matin", "Matti"],
        "[ORG_1]": ["Demofirma"],
    }
    session = _session(blocks, mapping, aliases)
    person = session.get("[PERSON_1]")
    org = session.get("[ORG_1]")
    assert person is not None and org is not None
    assert "Demofirma" in org.aliases

    spans = finding_highlight_spans(text, [person, org])
    person_spans = spans["[PERSON_1]"]
    org_spans = spans["[ORG_1]"]
    for form in ("Matti Virtanen", "Matin", "Matille"):
        assert _covered(text, form, person_spans), form
    assert _covered(text, "Demofirma", org_spans)
    assert _covered(text, "Oy Demofirma Ab", org_spans)
    for kept in ("Mattila", "Matinkylässä"):
        at = text.index(kept)
        assert not any(s <= at < e for s, e in person_spans), kept
    assert finding_matches_query(person, "matille")
    assert finding_matches_query(org, "demofirma")
    assert person.occurrence_count == len(person_spans)

    anon, active = session.apply()
    _assert_forms_absent(
        anon[0], ["Matti Virtanen", "Matin", "Matille", "Matti", "Demofirma", "Oy Demofirma Ab"]
    )
    assert "Mattila Oy" in anon[0]
    assert "Matinkylässä" in anon[0]
    assert "[PERSON_1]la" not in anon[0]
    assert "[PERSON_1]kylässä" not in anon[0]

    session.set_enabled("[PERSON_1]", False)
    anon, active = session.apply()
    _assert_forms_present(anon[0], ["Matti Virtanen", "Matin", "Matille"])
    assert "Mattila Oy" in anon[0]
    _assert_forms_absent(anon[0], ["Demofirma", "Oy Demofirma Ab"])
    cleared = surfaces_from_mapping(active, extra=session.active_alias_surfaces())
    assert {s.clear for s in cleared} == {"Oy Demofirma Ab", "Demofirma"}

    session.set_enabled("[PERSON_1]", True)
    anon, active = session.apply()
    _assert_forms_absent(
        anon[0], ["Matti Virtanen", "Matin", "Matille", "Matti", "Demofirma"]
    )
    restored = surfaces_from_mapping(active, extra=session.active_alias_surfaces())
    assert {"Matti", "Matin", "Matille", "Matti Virtanen", "Demofirma"} <= {
        s.clear for s in restored
    }

    src = tmp_path / "in.docx"
    from docx import Document

    document = Document()
    document.add_paragraph(text)
    table = document.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "Matti Virtanen, Matille, Demofirma"
    document.save(src)

    def _native(dest: Path, current: ReviewSession):
        stats = write_native_redacted(
            src,
            dest,
            current.active_mapping(),
            extra_surfaces=current.active_alias_surfaces(),
        )
        assert stats is not None
        return _docx_corpus(dest)

    session.set_enabled("[PERSON_1]", False)
    off = _native(tmp_path / "off.docx", session)
    _assert_forms_present(off, ["Matti Virtanen", "Matille", "Matin"])
    _assert_forms_absent(off, ["Demofirma", "Oy Demofirma Ab"])
    assert "Mattila Oy" in off

    session.set_enabled("[PERSON_1]", True)
    on = _native(tmp_path / "on.docx", session)
    _assert_forms_absent(
        on, ["Matti Virtanen", "Matin", "Matille", "Matti", "Demofirma", "Oy Demofirma Ab"]
    )
    assert "Mattila Oy" in on
    assert "Matinkylässä" in on
    assert "[PERSON_1]la" not in on

    import pymupdf as fitz

    pdf_src = tmp_path / "in.pdf"
    pdf_off = tmp_path / "off.pdf"
    pdf_on = tmp_path / "on.pdf"
    pdf = fitz.open()
    page = pdf.new_page()
    # Two short lines so the text layer is not clipped at the page edge.
    page.insert_text(
        (72, 72),
        "Matti Virtanen ja Matin sopimus. Mattila Oy voittaa.",
    )
    page.insert_text(
        (72, 96),
        "Palaveri on Matinkylässä. Matille soitettiin.",
    )
    page.insert_text(
        (72, 120),
        "Oy Demofirma Ab (myöhemmin Demofirma) vastaa.",
    )
    pdf.save(pdf_src)
    pdf.close()

    session.set_enabled("[PERSON_1]", False)
    write_native_redacted(
        pdf_src,
        pdf_off,
        session.active_mapping(),
        extra_surfaces=session.active_alias_surfaces(),
    )
    off_doc = fitz.open(pdf_off)
    off_pdf = off_doc[0].get_text()
    off_doc.close()
    _assert_forms_present(off_pdf, ["Matti Virtanen", "Matin", "Matille"])
    assert "Mattila" in off_pdf
    assert "Demofirma" not in off_pdf

    session.set_enabled("[PERSON_1]", True)
    write_native_redacted(
        pdf_src,
        pdf_on,
        session.active_mapping(),
        extra_surfaces=session.active_alias_surfaces(),
    )
    on_doc = fitz.open(pdf_on)
    on_pdf = on_doc[0].get_text()
    on_doc.close()
    assert "Mattila" in on_pdf
    assert "Matinkylässä" in on_pdf
    _assert_forms_absent(
        on_pdf, ["Matti Virtanen", "Matin", "Matille", "Demofirma", "Oy Demofirma Ab"]
    )


def test_review_redacts_engine_org_short_form():
    text = (
        "Oy Demofirma Ab (myöhemmin Demofirma) sitoutuu toimittamaan. "
        "Demofirma vastaa viivästyksistä."
    )
    cfg = AnonymizerConfig(mode="strict", lang="fi")
    cfg.apply_mode()
    result = DocumentAnonymizer(cfg).anonymize_text(text, lang_flag="fi")
    org = next(
        ph for ph, original in result.mapping.items() if original == "Oy Demofirma Ab"
    )
    assert "Demofirma" in (result.alias_surfaces.get(org) or [])
    session = _session([text], result.mapping, result.alias_surfaces)
    finding = session.get(org)
    assert finding is not None
    spans = finding_highlight_spans(text, [finding])[org]
    short_at = text.index("myöhemmin Demofirma") + len("myöhemmin ")
    assert any(start == short_at and text[start:end] == "Demofirma" for start, end in spans)
    anon, _active = session.apply()
    _assert_forms_absent(anon[0], ["Demofirma", "Oy Demofirma Ab"])

    session.set_enabled(org, False)
    anon, active = session.apply()
    assert "Oy Demofirma Ab" in anon[0]
    assert "myöhemmin Demofirma" in anon[0]
    surfaces = surfaces_from_mapping(active, extra=session.active_alias_surfaces())
    assert all(item.clear not in {"Demofirma", "Oy Demofirma Ab"} for item in surfaces)

    session.set_enabled(org, True)
    _anon, active = session.apply()
    surfaces = surfaces_from_mapping(active, extra=session.active_alias_surfaces())
    assert any(item.clear == "Demofirma" and item.placeholder == org for item in surfaces)


def test_review_finnish_inflected_names_65(fi_names, tmp_path: Path):
    blocks = fi_names["blocks"]
    result = fi_names["result"]
    doc = fi_names["doc"]
    session = _session(blocks, result.mapping, result.alias_surfaces)
    people = _person_findings(session)
    forms: list[str] = []
    for finding in people:
        forms.extend(linked_surfaces(finding.original, finding.aliases))
    assert len(people) == 6
    assert len(forms) == 65
    assert len(set(forms)) == 65

    joined = "\n\n".join(blocks)
    span_map = finding_highlight_spans(joined, people)
    all_spans = [span for spans in span_map.values() for span in spans]
    assert len(all_spans) == 85
    assert sum(f.occurrence_count for f in people) == 85
    for form in forms:
        owner = next(
            f.placeholder
            for f in people
            if form in linked_surfaces(f.original, f.aliases)
        )
        assert _covered(joined, form, span_map[owner]), form
        assert any(joined[start:end] == form for start, end in span_map[owner]), form

    anon, _active = session.apply()
    review_mentions = len(_PERSON_TAG.findall("\n\n".join(anon)))
    engine_mentions = len(_PERSON_TAG.findall("\n\n".join(fi_names["engine_blocks"])))
    assert review_mentions == 85
    assert engine_mentions == 85
    _assert_forms_absent("\n\n".join(anon), forms)
    # Ordinary words that share a prefix with a name stay visible.
    assert "Samoin" in "\n\n".join(anon)
    assert "Asiakas" in "\n\n".join(anon)

    table_had_name = False
    for block, redacted in zip(doc.blocks, anon, strict=True):
        if block.kind != BlockKind.TABLE_CELL:
            continue
        if any(form_in_text(block.text, form) for form in forms):
            table_had_name = True
        _assert_forms_absent(redacted, forms)
    assert table_had_name

    dest = tmp_path / "out.docx"
    stats = write_native_redacted(
        FI_SAMPLE,
        dest,
        session.active_mapping(),
        extra_surfaces=session.active_alias_surfaces(),
    )
    assert stats is not None
    native = _docx_corpus(dest)
    _assert_forms_absent(native, forms)
    assert "Samoin" in native
    assert "Asiakas" in native

    sami = next(f for f in people if f.original == "Sami Lindholm")
    sami_forms = linked_surfaces(sami.original, sami.aliases)
    others = [form for form in forms if form not in sami_forms]
    session.set_enabled(sami.placeholder, False)
    cleared, active = session.apply()
    cleared_text = "\n\n".join(cleared)
    _assert_forms_present(cleared_text, sami_forms)
    _assert_forms_absent(cleared_text, others)
    native_surfaces = surfaces_from_mapping(
        active, extra=session.active_alias_surfaces()
    )
    native_clears = {item.clear for item in native_surfaces}
    assert not (set(sami_forms) & native_clears)
    assert set(others) <= native_clears

    off = tmp_path / "off.docx"
    write_native_redacted(
        FI_SAMPLE,
        off,
        active,
        extra_surfaces=session.active_alias_surfaces(),
    )
    off_text = _docx_corpus(off)
    _assert_forms_present(off_text, sami_forms)
    _assert_forms_absent(off_text, others)

    session.set_enabled(sami.placeholder, True)
    restored, active = session.apply()
    _assert_forms_absent("\n\n".join(restored), forms)
    back = surfaces_from_mapping(active, extra=session.active_alias_surfaces())
    assert set(forms) <= {item.clear for item in back}


def test_tk_index_and_alias_search():
    text = "ab\ncd"
    assert text_offset_to_tk_index(text, 0) == "1.0"
    assert text_offset_to_tk_index(text, 2) == "1.2"
    assert text_offset_to_tk_index(text, 3) == "2.0"
    assert text_offset_to_tk_index(text, 5) == "2.2"
    session = _session(
        ["Samille"],
        {"[PERSON_1]": "Sami Lindholm"},
        {"[PERSON_1]": ["Samille"]},
    )
    finding = session.get("[PERSON_1]")
    assert finding is not None
    assert finding_matches_query(finding, "samille")
    assert not finding_matches_query(finding, "mattila")


def test_cli_review_and_reject_keep_linked_surfaces(tmp_path: Path, monkeypatch):
    mapping = {"[PERSON_1]": "Sami Lindholm", "[PHONE_1]": "0401234567"}
    aliases = {"[PERSON_1]": ["Samille"]}
    seen: dict = {}

    def fake_blocks(self, blocks_text_list, lang_flag=None, progress=None):
        anon = []
        for block in blocks_text_list:
            text = block.replace("Sami Lindholm", "[PERSON_1]").replace(
                "Samille", "[PERSON_1]"
            )
            text = text.replace("0401234567", "[PHONE_1]")
            anon.append(text)
        result = AnonymizeResult(
            anonymized_text="\n\n".join(anon),
            entity_counts={"PERSON": 1, "PHONE_NUMBER": 1},
            mapping=dict(mapping),
            language=LanguageDecision(
                mode="forced",
                detected=["fi"],
                nlp_passes=["fi"],
                reason="test",
            ),
            mode=self.config.mode,
            redact_style=self.config.redact_style,
            alias_surfaces={key: list(value) for key, value in aliases.items()},
        )
        return anon, result

    def fake_review(review_mapping, **kwargs):
        seen["alias_surfaces"] = kwargs.get("alias_surfaces")
        return ReviewSession.from_mapping(
            kwargs.get("original_blocks") or [],
            review_mapping,
            alias_surfaces=kwargs.get("alias_surfaces"),
        )

    monkeypatch.setattr("anonymizer.cli.require_review_capable", lambda *a, **k: None)
    monkeypatch.setattr(
        "anonymizer.cli.DocumentAnonymizer.anonymize_blocks", fake_blocks
    )
    monkeypatch.setattr("anonymizer.cli.interactive_review", fake_review)

    src = tmp_path / "note.txt"
    src.write_text(
        "Kirje Samille ja Sami Lindholm, puh 0401234567.\n", encoding="utf-8"
    )
    out = tmp_path / "out.md"
    reviewed = _invoke([str(src), "-o", str(out), "--review", "-q", "--lang", "fi"])
    assert reviewed.exit_code == 0, reviewed.output
    assert seen["alias_surfaces"]["[PERSON_1]"] == ["Samille"]
    body = out.read_text(encoding="utf-8")
    assert "Samille" not in body
    assert "Sami Lindholm" not in body
    assert "0401234567" not in body
    assert "[PERSON_1]" in body

    rejected = tmp_path / "rejected.md"
    result = _invoke(
        [str(src), "-o", str(rejected), "--reject", "PHONE_1", "-q", "--lang", "fi"]
    )
    assert result.exit_code == 0, result.output
    kept = rejected.read_text(encoding="utf-8")
    assert "0401234567" in kept
    assert "Samille" not in kept
    assert "Sami Lindholm" not in kept


def test_review_redacts_newline_wrapped_name_unless_rejected():
    """``Sami\\nLindholm`` follows the finding, same as a normal run."""
    text = "Hei\nSami\nLindholm\nja Maija Korhonen."
    session = _session(
        [text],
        {"[PERSON_1]": "Sami Lindholm", "[PERSON_2]": "Maija Korhonen"},
        {},
    )
    anon, _active = session.apply()
    assert "Sami\nLindholm" not in anon[0]
    assert not form_in_text(anon[0], "Sami")
    assert not form_in_text(anon[0], "Lindholm")
    assert "Maija Korhonen" not in anon[0]
    assert "[PERSON_1]" in anon[0]
    assert "[PERSON_2]" in anon[0]

    session.set_enabled("[PERSON_1]", False)
    anon, _active = session.apply()
    assert "Sami\nLindholm" in anon[0]
    assert "Maija Korhonen" not in anon[0]
    assert "[PERSON_1]" not in anon[0]

    session.set_enabled("[PERSON_2]", False)
    anon, _active = session.apply()
    assert "Sami\nLindholm" in anon[0]
    assert "Maija Korhonen" in anon[0]
    assert "[PERSON_" not in anon[0]


def test_review_redacts_orphan_all_caps_surname_unless_rejected():
    """A lone ``VIRTANEN`` line follows ``SAMI VIRTANEN`` when that finding is on."""
    text = "Nimi\nSAMI VIRTANEN\n\nVIRTANEN\n"
    session = _session([text], {"[PERSON_1]": "SAMI VIRTANEN"}, {})
    anon, _active = session.apply()
    assert "SAMI VIRTANEN" not in anon[0]
    assert not re.search(r"(?m)^VIRTANEN\s*$", anon[0])
    assert "[PERSON_1]" in anon[0]

    session.set_enabled("[PERSON_1]", False)
    anon, _active = session.apply()
    assert "SAMI VIRTANEN" in anon[0]
    assert re.search(r"(?m)^VIRTANEN\s*$", anon[0])
    assert "[PERSON_1]" not in anon[0]


def test_review_redacts_leftover_all_caps_person_token_unless_rejected():
    """A leftover ALL-CAPS token is removed only while its person finding is on."""
    text = "Muistiinpano MIKAEL ja MIKAEL KORHONEN. MIKAELINEN jää. Mattila Oy."
    session = _session([text], {"[PERSON_1]": "MIKAEL KORHONEN"}, {})
    anon, _active = session.apply()
    assert "Muistiinpano MIKAEL ja" not in anon[0]
    assert "MIKAEL KORHONEN" not in anon[0]
    assert "MIKAELINEN" in anon[0]
    assert "Mattila Oy" in anon[0]
    assert "[PERSON_1]" in anon[0]

    session.set_enabled("[PERSON_1]", False)
    anon, _active = session.apply()
    assert "Muistiinpano MIKAEL ja" in anon[0]
    assert "MIKAEL KORHONEN" in anon[0]
    assert "MIKAELINEN" in anon[0]
    assert "[PERSON_1]" not in anon[0]


def test_rejected_name_is_not_clipped_by_another_caps_pass():
    """Turning Maija off must leave her surname intact while Sami stays redacted."""
    text = "SAMI VIRTANEN tapasi MAIJA VIRTANEN."
    session = _session(
        [text],
        {"[PERSON_1]": "SAMI VIRTANEN", "[PERSON_2]": "MAIJA VIRTANEN"},
        {},
    )
    session.set_enabled("[PERSON_2]", False)
    anon, _active = session.apply()
    assert "MAIJA VIRTANEN" in anon[0]
    assert "SAMI VIRTANEN" not in anon[0]
    assert "[PERSON_2]" not in anon[0]


def test_add_redaction_keeps_selected_alias_casing():
    """Re-enabling via ``samille`` must redact that casing, not only ``Samille``."""
    blocks = ["Kirje samille, Samille ja Sami Lindholm."]
    session = _session(
        blocks,
        {"[PERSON_1]": "Sami Lindholm"},
        {"[PERSON_1]": ["Samille"]},
    )
    session.set_enabled("[PERSON_1]", False)
    again = session.add_redaction("samille", "PERSON")
    assert again.placeholder == "[PERSON_1]"
    assert again.enabled is True
    assert again.original == "Sami Lindholm"
    assert "samille" in again.aliases
    assert "Samille" in again.aliases
    anon, _active = session.apply()
    assert "samille" not in anon[0]
    assert "Samille" not in anon[0]
    assert "Sami Lindholm" not in anon[0]
    assert "[PERSON_1]" in anon[0]


def test_enabled_newline_wrap_beats_rejected_shorter_token():
    """``Sami\\nLindholm`` stays one redaction when ``Lindholm`` is turned off."""
    text = "Hei\nSami\nLindholm\nja Lindholm."
    session = _session(
        [text],
        {"[PERSON_1]": "Sami Lindholm", "[PERSON_2]": "Lindholm"},
        {},
    )
    session.set_enabled("[PERSON_2]", False)
    anon, _active = session.apply()
    assert anon[0] == "Hei\n[PERSON_1]\nja Lindholm."


def test_rejected_newline_wrap_stays_unredacted():
    """A turned-off name split across a line comes back whole."""
    text = "Hei\nSami\nLindholm\nja Maija Korhonen."
    session = _session(
        [text],
        {"[PERSON_1]": "Sami Lindholm", "[PERSON_2]": "Maija Korhonen"},
        {},
    )
    session.set_enabled("[PERSON_1]", False)
    anon, _active = session.apply()
    assert anon[0] == "Hei\nSami\nLindholm\nja [PERSON_2]."


def test_rejected_wrapped_all_caps_stays_while_shared_surname_is_redacted():
    """``MAIJA\\nVIRTANEN`` is not clipped by an enabled ``SAMI VIRTANEN``."""
    text = "SAMI VIRTANEN\nMAIJA\nVIRTANEN"
    session = _session(
        [text],
        {"[PERSON_1]": "SAMI VIRTANEN", "[PERSON_2]": "MAIJA VIRTANEN"},
        {},
    )
    session.set_enabled("[PERSON_2]", False)
    anon, _active = session.apply()
    assert anon[0] == "[PERSON_1]\nMAIJA\nVIRTANEN"
    assert "[PERSON_2]" not in anon[0]


def test_preexisting_shield_text_survives_rejected_surface():
    """A literal sentinel already in the document is not a shield slot."""
    literal = "\uE000\uE0010\uE002"
    text = f"{literal} SAMI VIRTANEN tapasi MAIJA VIRTANEN."
    session = _session(
        [text],
        {"[PERSON_1]": "SAMI VIRTANEN", "[PERSON_2]": "MAIJA VIRTANEN"},
        {},
    )
    session.set_enabled("[PERSON_2]", False)
    anon, _active = session.apply()
    assert anon[0] == f"{literal} [PERSON_1] tapasi MAIJA VIRTANEN."
    assert anon[0].count(literal) == 1


def test_unbounded_digit_surface_does_not_eat_shielded_rejection():
    """Bare ``0`` / ``1`` surfaces must not rewrite a shield or a rejected name."""
    text = "0 1 SAMI VIRTANEN tapasi MAIJA VIRTANEN ja LIISA VIRTANEN."
    session = _session(
        [text],
        {
            "[PERSON_1]": "SAMI VIRTANEN",
            "[PERSON_2]": "MAIJA VIRTANEN",
            "[PERSON_3]": "LIISA VIRTANEN",
            "[NUM_1]": "0",
            "[NUM_2]": "1",
        },
        {},
    )
    session.set_enabled("[PERSON_2]", False)
    session.set_enabled("[PERSON_3]", False)
    anon, _active = session.apply()
    assert "tapasi MAIJA VIRTANEN ja LIISA VIRTANEN." in anon[0]
    assert anon[0].count("MAIJA VIRTANEN") == 1
    assert anon[0].count("LIISA VIRTANEN") == 1
    assert anon[0].count("VIRTANEN") == 2
    assert "SAMI VIRTANEN" not in anon[0]
    assert "\uE000" not in anon[0]
    assert "\uE002" not in anon[0]
    assert "0" not in anon[0]


def test_add_redaction_keeps_previous_canonical_casing():
    """Replacing the canonical string must not drop the previous exact casing."""
    blocks = ["Nimi Samille ja myös samille."]
    session = ReviewSession.from_mapping(blocks, {"[PERSON_1]": "Samille"})
    session.set_enabled("[PERSON_1]", False)
    again = session.add_redaction("samille", "PERSON")
    assert again.placeholder == "[PERSON_1]"
    assert again.original == "samille"
    assert "Samille" in again.aliases
    assert "samille" not in again.aliases
    anon, _active = session.apply()
    assert "Samille" not in anon[0]
    assert "samille" not in anon[0]
    assert "[PERSON_1]" in anon[0]


_ORG_CAPS = "POHJOLAN PILVIPALVELUT OY"
_ORG_TITLE = "Pohjolan Pilvipalvelut Oy"
_ORG2_CAPS = "ETELÄ-SUOMEN LOGISTIIKKARATKAISUT OY"
_ORG2_TITLE = "Etelä-Suomen Logistiikkaratkaisut Oy"
_PERSON_COUNTS = {
    "[PERSON_1]": 25,
    "[PERSON_2]": 15,
    "[PERSON_3]": 12,
    "[PERSON_4]": 12,
    "[PERSON_5]": 12,
    "[PERSON_6]": 9,
}


def _org_case_session(text: str) -> ReviewSession:
    return _session(
        [text],
        {"[ORG_1]": _ORG_TITLE, "[ORG_2]": _ORG2_TITLE},
        {"[ORG_1]": [_ORG_CAPS], "[ORG_2]": [_ORG2_CAPS]},
    )


def test_review_all_caps_org_case_variant_active_and_rejected(tmp_path: Path):
    """ALL-CAPS org casings are highlighted, counted, redacted, and sent to native output.

    Turning the finding off puts that casing back and drops it from the
    surface list native DOCX/PDF redaction searches.
    """
    text = (
        f"{_ORG_TITLE} sopii.\n{_ORG_CAPS}\n"
        f"Toimittaja | {_ORG2_CAPS}\nAsiakas"
    )
    session = _org_case_session(text)
    org = session.get("[ORG_1]")
    other = session.get("[ORG_2]")
    assert org is not None and other is not None
    assert org.aliases == [_ORG_CAPS]
    assert org.occurrence_count == 2
    assert other.occurrence_count == 1

    span_map = finding_highlight_spans(text, [org, other])
    assert _covered(text, _ORG_CAPS, span_map["[ORG_1]"])
    assert _covered(text, _ORG_TITLE, span_map["[ORG_1]"])
    assert _covered(text, _ORG2_CAPS, span_map["[ORG_2]"])

    anon, active = session.apply()
    assert anon[0].count("[ORG_1]") == 2
    assert anon[0].count("[ORG_2]") == 1
    _assert_forms_absent(anon[0], [_ORG_TITLE, _ORG_CAPS, _ORG2_TITLE, _ORG2_CAPS])
    on_surfaces = surfaces_from_mapping(active, extra=session.active_alias_surfaces())
    on_clears = {item.clear for item in on_surfaces}
    assert {_ORG_TITLE, _ORG_CAPS, _ORG2_TITLE, _ORG2_CAPS} <= on_clears

    docx_src = tmp_path / "orgs.docx"
    docx_out = tmp_path / "orgs-out.docx"
    from docx import Document

    document = Document()
    document.add_paragraph(f"{_ORG_TITLE} sopii.")
    document.add_paragraph(_ORG_CAPS)
    document.add_paragraph(f"Toimittaja | {_ORG2_CAPS}")
    document.add_paragraph("Asiakas")
    document.save(docx_src)
    write_native_redacted(
        docx_src,
        docx_out,
        active,
        extra_surfaces=session.active_alias_surfaces(),
    )
    native = _docx_corpus(docx_out)
    _assert_forms_absent(native, [_ORG_TITLE, _ORG_CAPS, _ORG2_CAPS])

    import pymupdf as fitz

    pdf_src = tmp_path / "orgs.pdf"
    pdf_out = tmp_path / "orgs-out.pdf"
    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_text((72, 72), f"{_ORG_TITLE} sopii.")
    page.insert_text((72, 96), _ORG_CAPS)
    page.insert_text((72, 120), _ORG2_CAPS)
    pdf.save(pdf_src)
    pdf.close()
    write_native_redacted(
        pdf_src,
        pdf_out,
        active,
        extra_surfaces=session.active_alias_surfaces(),
    )
    redacted_pdf = fitz.open(pdf_out)
    pdf_text = redacted_pdf[0].get_text()
    redacted_pdf.close()
    _assert_forms_absent(pdf_text, [_ORG_TITLE, _ORG_CAPS, _ORG2_CAPS])

    session.set_enabled("[ORG_1]", False)
    kept_highlights = finding_highlight_spans(
        text, [f for f in session.findings if f.enabled]
    )
    assert "[ORG_1]" not in kept_highlights
    assert _covered(text, _ORG2_CAPS, kept_highlights["[ORG_2]"])
    anon, active = session.apply()
    assert _ORG_TITLE in anon[0]
    assert _ORG_CAPS in anon[0]
    assert _ORG2_CAPS not in anon[0]
    assert "[ORG_1]" not in anon[0]
    assert "[ORG_2]" in anon[0]
    off_surfaces = surfaces_from_mapping(active, extra=session.active_alias_surfaces())
    off_clears = {item.clear for item in off_surfaces}
    assert _ORG_CAPS not in off_clears
    assert _ORG_TITLE not in off_clears
    assert _ORG2_CAPS in off_clears

    rejected_docx = tmp_path / "orgs-rejected.docx"
    write_native_redacted(
        docx_src,
        rejected_docx,
        active,
        extra_surfaces=session.active_alias_surfaces(),
    )
    rejected_native = _docx_corpus(rejected_docx)
    _assert_forms_present(rejected_native, [_ORG_TITLE, _ORG_CAPS])
    _assert_forms_absent(rejected_native, [_ORG2_CAPS])


def test_case_variant_does_not_cross_a_token_boundary():
    """A cased alias stays on its own tokens (``Mattila Oy``, ``Matinkylässä``)."""
    text = (
        "Matti Virtanen ja MATTI VIRTANEN sopivat. "
        "Mattila Oy voittaa. Palaveri on Matinkylässä."
    )
    session = _session(
        [text],
        {"[PERSON_1]": "Matti Virtanen"},
        {"[PERSON_1]": ["MATTI VIRTANEN", "Matti"]},
    )
    span_map = finding_highlight_spans(text, [session.get("[PERSON_1]")])
    assert _covered(text, "MATTI VIRTANEN", span_map["[PERSON_1]"])
    assert _covered(text, "Matti Virtanen", span_map["[PERSON_1]"])
    assert not _covered(text, "Mattila", span_map["[PERSON_1]"])
    anon, _active = session.apply()
    assert "Matti Virtanen" not in anon[0]
    assert "MATTI VIRTANEN" not in anon[0]
    assert "Mattila Oy" in anon[0]
    assert "Matinkylässä" in anon[0]
    assert "[PERSON_1]la" not in anon[0]

    session.set_enabled("[PERSON_1]", False)
    anon, _active = session.apply()
    assert "MATTI VIRTANEN" in anon[0]
    assert "Mattila Oy" in anon[0]
    assert "[PERSON_1]" not in anon[0]


def test_engine_publishes_all_caps_org_case_variant():
    """The engine map, not only a hand-built session, keeps the ALL-CAPS surface."""
    blocks = [
        "Toimittaja Pohjolan Pilvipalvelut Oy vastaa toimituksesta.",
        "POHJOLAN PILVIPALVELUT OY\nToimittaja",
    ]
    cfg = AnonymizerConfig(mode="strict", lang="fi")
    cfg.apply_mode()
    engine_blocks, result = DocumentAnonymizer(cfg).anonymize_blocks(
        blocks, lang_flag="fi"
    )
    org = next(
        ph
        for ph, original in result.mapping.items()
        if original == _ORG_TITLE or _ORG_CAPS in (result.alias_surfaces.get(ph) or [])
    )
    surfaces = linked_surfaces(
        result.mapping[org], result.alias_surfaces.get(org)
    )
    assert _ORG_TITLE in surfaces
    assert _ORG_CAPS in surfaces
    session = ReviewSession.from_mapping(
        blocks,
        result.mapping,
        alias_surfaces=result.alias_surfaces,
        redaction_spans=result.redaction_spans,
    )
    anon, _active = session.apply()
    assert anon == engine_blocks
    assert _ORG_CAPS not in "\n\n".join(anon)
    assert "[ORG_" in "\n\n".join(anon)
    finding = session.get(org)
    assert finding is not None
    joined = "\n\n".join(blocks)
    spans = finding_highlight_spans(joined, [finding])[org]
    assert _covered(joined, _ORG_CAPS, spans)


def test_review_accept_all_matches_engine_on_fi_service_agreement(fi_names):
    """Accept-all review matches ``--no-review`` on the Finnish service agreement.

    Includes the signature block where ``--no-review`` redacts both ALL-CAPS
    company names and a plain review sweep used to leave them in clear text.
    """
    blocks = fi_names["blocks"]
    result = fi_names["result"]
    engine_blocks = fi_names["engine_blocks"]
    assert _ORG_CAPS in (result.alias_surfaces.get("[ORG_1]") or [])
    assert _ORG2_CAPS in (result.alias_surfaces.get("[ORG_2]") or [])

    session = ReviewSession.from_mapping(
        blocks,
        result.mapping,
        alias_surfaces=result.alias_surfaces,
        redaction_spans=result.redaction_spans,
    )
    anon, _active = session.apply()
    assert anon == engine_blocks
    text = "\n\n".join(anon)
    assert text.count("[ORG_1]") == 6
    assert text.count("[ORG_2]") == 6
    assert _ORG_CAPS not in text
    assert _ORG2_CAPS not in text
    assert _ORG_TITLE not in text
    assert _ORG2_TITLE not in text
    for tag, count in _PERSON_COUNTS.items():
        assert text.count(tag) == count

    joined = "\n\n".join(blocks)
    orgs = [session.get("[ORG_1]"), session.get("[ORG_2]")]
    assert all(org is not None for org in orgs)
    span_map = finding_highlight_spans(joined, orgs)
    assert _covered(joined, _ORG_CAPS, span_map["[ORG_1]"])
    assert _covered(joined, _ORG2_CAPS, span_map["[ORG_2]"])
    assert session.get("[ORG_1]").occurrence_count == 6
    assert session.get("[ORG_2]").occurrence_count == 6
    surfaces = surfaces_from_mapping(
        session.active_mapping(), extra=session.active_alias_surfaces()
    )
    clears = {item.clear for item in surfaces}
    assert {_ORG_CAPS, _ORG2_CAPS, _ORG_TITLE, _ORG2_TITLE} <= clears

    # Default review keeps spaCy proposals clear. That save still matches.
    review_mapping = dict(result.mapping)
    review_mapping.update(result.proposals)
    cli_session = ReviewSession.from_mapping(
        blocks,
        review_mapping,
        pre_keep_clear=list(result.proposals),
        alias_surfaces=result.alias_surfaces,
        redaction_spans=result.redaction_spans,
    )
    cli_anon, _cli_active = cli_session.apply()
    assert cli_anon == engine_blocks

    session.set_enabled("[ORG_1]", False)
    rejected, active = session.apply()
    rejected_text = "\n\n".join(rejected)
    assert _ORG_CAPS in rejected_text
    assert _ORG_TITLE in rejected_text
    assert _ORG2_CAPS not in rejected_text
    assert _ORG2_TITLE not in rejected_text
    assert "[ORG_1]" not in rejected_text
    assert rejected_text.count("[ORG_2]") == 6
    rejected_clears = {
        item.clear
        for item in surfaces_from_mapping(
            active, extra=session.active_alias_surfaces()
        )
    }
    assert _ORG_CAPS not in rejected_clears
    assert _ORG_TITLE not in rejected_clears
    assert _ORG2_CAPS in rejected_clears

    session.set_enabled("[ORG_1]", True)
    restored, _active = session.apply()
    assert restored == engine_blocks


def test_accept_all_longer_manual_redaction_wraps_engine_span():
    """A longer added name covers the engine span inside it.

    Painting ``Virtanen`` first would leave ``Matti`` in the clear, including
    when the given name sits on the previous line.
    """
    text = "Sopimus Matti Virtanen kanssa.\nMatti\nVirtanen allekirjoittaa."
    first = text.index("Virtanen")
    second = text.index("Virtanen", first + 1)
    width = len("Virtanen")
    session = ReviewSession.from_mapping(
        [text],
        {"[PERSON_1]": "Virtanen"},
        redaction_spans=[
            (0, first, first + width, "[PERSON_1]", "Virtanen"),
            (0, second, second + width, "[PERSON_1]", "Virtanen"),
        ],
    )
    added = session.add_redaction("Matti Virtanen", "PERSON")
    assert added.placeholder == "[PERSON_2]"
    anon, _active = session.apply()
    assert anon[0] == "Sopimus [PERSON_2] kanssa.\n[PERSON_2] allekirjoittaa."
    assert "Matti" not in anon[0]
    assert "Virtanen" not in anon[0]


def test_accept_all_enabled_proposal_wraps_engine_span():
    """Enabling a longer proposal redacts the tokens around the engine span."""
    text = "Toimittaja Acme Consulting Oy laskuttaa."
    start = text.index("Acme")
    session = ReviewSession.from_mapping(
        [text],
        {"[ORG_1]": "Acme", "[ORG_2]": "Acme Consulting Oy"},
        pre_keep_clear=["[ORG_2]"],
        redaction_spans=[(0, start, start + len("Acme"), "[ORG_1]", "Acme")],
    )
    proposal = session.get("[ORG_2]")
    assert proposal is not None and proposal.enabled is False
    session.set_enabled("[ORG_2]", True)
    anon, _active = session.apply()
    assert anon[0] == "Toimittaja [ORG_2] laskuttaa."
    assert "Acme" not in anon[0]
    assert "Consulting" not in anon[0]
    assert "Oy" not in anon[0]


def test_multiword_surface_keeps_token_edges():
    """``ACME OY`` must not match inside ``ACME OYJ``.

    A following period or wrapping parentheses is still that surface. A
    surface that already ends in punctuation keeps the following letter.
    """
    text = "ACME OYJ toimittaa. ACME OY laskuttaa. Katso ACME OY. Ja (ACME OY) myös."
    hits = [text[start:end] for start, end in find_surface_spans(text, "ACME OY")]
    assert hits == ["ACME OY", "ACME OY", "ACME OY"]
    replaced = replace_surface_form(text, "ACME OY", "[ORG_1]")
    assert replaced.startswith("ACME OYJ")
    assert "[ORG_1]J" not in replaced
    assert replaced.count("[ORG_1]") == 3
    assert find_surface_spans("ACME OY.J", "ACME OY.") == [(0, len("ACME OY."))]
    assert replace_surface_form("ACME OY.J", "ACME OY.", "[ORG_1]") == "[ORG_1]J"

    session = _session(
        [text],
        {"[ORG_1]": "Acme Oy"},
        {"[ORG_1]": ["ACME OY"]},
    )
    anon, _active = session.apply()
    assert anon[0].startswith("ACME OYJ")
    assert "[ORG_1]J" not in anon[0]
    assert anon[0].count("[ORG_1]") == 3
    assert "ACME OY" not in anon[0].replace("ACME OYJ", "")


def test_rejecting_one_finding_keeps_dual_typed_placeholder():
    """Rejecting an unrelated finding must not retarget a kept dual-typed span.

    ``Helsinki`` is both ``[LOCATION_1]`` and ``[CITY_1]``. The engine wrote
    the location tag. Dropping every span because ``ACME OY`` was rejected
    would let the sweep switch the word to the city tag.
    """
    text = "Helsinki ja ACME OY."
    city = text.index("Helsinki")
    org = text.index("ACME OY")
    session = ReviewSession.from_mapping(
        [text],
        {
            "[CITY_1]": "Helsinki",
            "[LOCATION_1]": "Helsinki",
            "[ORG_1]": "ACME OY",
        },
        redaction_spans=[
            (0, city, city + len("Helsinki"), "[LOCATION_1]", "Helsinki"),
            (0, org, org + len("ACME OY"), "[ORG_1]", "ACME OY"),
        ],
    )
    anon, _active = session.apply()
    assert anon[0] == "[LOCATION_1] ja [ORG_1]."

    session.set_enabled("[ORG_1]", False)
    anon, _active = session.apply()
    assert anon[0] == "[LOCATION_1] ja ACME OY."
    assert "[CITY_1]" not in anon[0]


def test_enabled_proposal_redacts_unseen_casings_without_leaking():
    """A proposal keeps every casing, and only once Review turns it on.

    An unseen casing of an entity the automatic sweep already accepted stays
    off that finding. ``--no-review`` and an unchecked proposal leave every
    proposal casing in the clear.
    """
    from presidio_analyzer import RecognizerResult

    text = (
        "Toimittaja Acme Oy laskuttaa. "
        "Myöhemmin ACME Oy vahvistaa. "
        "Ehdotus ACME OY jää näkyviin. "
        "Northwind Traders ilmoitti. "
        "NORTHWIND TRADERS vahvisti. "
        "Ja northwind traders vielä."
    )

    def span(surface: str) -> RecognizerResult:
        start = text.index(surface)
        return RecognizerResult(
            entity_type="ORG",
            start=start,
            end=start + len(surface),
            score=0.9,
        )

    entity_map = EntityMap()
    auto = [span("Acme Oy"), span("ACME Oy")]
    no_review, entity_map, _hits = apply_stable_placeholders(
        text, auto, entity_map=entity_map
    )
    no_review = apply_known_surfaces(no_review, entity_map)
    auto_placeholder = next(
        ph for ph, original in entity_map.reverse.items() if original == "Acme Oy"
    )
    auto_casings = list(entity_map.extra_clears.get(auto_placeholder) or [])
    assert auto_casings == ["ACME Oy"]

    proposals, proposal_casings = _assign_proposal_placeholders(
        [
            span("ACME OY"),
            span("Northwind Traders"),
            span("NORTHWIND TRADERS"),
            span("northwind traders"),
            span("Northwind Traders"),
        ],
        text,
        entity_map,
        set(entity_map.reverse),
    )
    assert list(proposals) == ["[ORG_2]"]
    assert proposals["[ORG_2]"] == "Northwind Traders"
    assert proposal_casings["[ORG_2]"] == [
        "NORTHWIND TRADERS",
        "northwind traders",
    ]
    assert "[ORG_2]" not in entity_map.reverse
    assert entity_map.extra_clears.get(auto_placeholder) == ["ACME Oy"]
    assert "ACME OY" not in (entity_map.extra_clears.get(auto_placeholder) or [])
    assert auto_placeholder not in proposal_casings

    # The live map is unchanged, so a later sweep still cannot see the proposal.
    assert apply_known_surfaces(no_review, entity_map) == no_review
    swept = apply_known_surfaces(text, entity_map)
    _assert_forms_present(
        swept, ["ACME OY", "Northwind Traders", "NORTHWIND TRADERS", "northwind traders"]
    )
    _assert_forms_absent(swept, ["Acme Oy", "ACME Oy"])
    _assert_forms_present(
        no_review,
        ["ACME OY", "Northwind Traders", "NORTHWIND TRADERS", "northwind traders"],
    )
    _assert_forms_absent(no_review, ["Acme Oy", "ACME Oy"])

    aliases = _alias_surfaces_for_result(entity_map, proposal_casings)
    assert aliases[auto_placeholder] == ["ACME Oy"]
    assert aliases["[ORG_2]"] == ["NORTHWIND TRADERS", "northwind traders"]
    no_review_surfaces = surfaces_from_mapping(dict(entity_map.reverse), extra=aliases)
    no_review_clears = {item.clear for item in no_review_surfaces}
    assert "NORTHWIND TRADERS" not in no_review_clears
    assert "northwind traders" not in no_review_clears
    assert "Northwind Traders" not in no_review_clears
    assert "ACME OY" not in no_review_clears
    assert "Acme Oy" in no_review_clears
    assert "ACME Oy" in no_review_clears

    review_mapping = dict(entity_map.reverse)
    review_mapping.update(proposals)
    session = ReviewSession.from_mapping(
        [text],
        review_mapping,
        pre_keep_clear=list(proposals),
        alias_surfaces=aliases,
    )
    proposal = session.get("[ORG_2]")
    assert proposal is not None and proposal.enabled is False
    assert proposal.aliases == ["NORTHWIND TRADERS", "northwind traders"]
    unchecked, _active = session.apply()
    _assert_forms_present(
        unchecked[0],
        ["ACME OY", "Northwind Traders", "NORTHWIND TRADERS", "northwind traders"],
    )
    _assert_forms_absent(unchecked[0], ["Acme Oy", "ACME Oy"])
    unchecked_clears = {
        item.clear
        for item in surfaces_from_mapping(
            session.active_mapping(), extra=session.active_alias_surfaces()
        )
    }
    assert "NORTHWIND TRADERS" not in unchecked_clears
    assert "Northwind Traders" not in unchecked_clears

    session.set_enabled("[ORG_2]", True)
    saved, active = session.apply()
    _assert_forms_absent(
        saved[0],
        [
            "Northwind Traders",
            "NORTHWIND TRADERS",
            "northwind traders",
            "Acme Oy",
            "ACME Oy",
        ],
    )
    assert "ACME OY" in saved[0]
    assert active["[ORG_2]"] == "Northwind Traders"
    assert "NORTHWIND TRADERS" in (session.active_alias_surfaces().get("[ORG_2]") or [])
    assert "northwind traders" in (session.active_alias_surfaces().get("[ORG_2]") or [])
    assert saved[0].count("[ORG_2]") == 3
    assert auto_placeholder in active
    assert active[auto_placeholder] == "Acme Oy"
