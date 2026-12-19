"""FinBERT is a benchmark and an opt-in Finnish backend. spaCy stays the default."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from presidio_analyzer import RecognizerResult

from anonymizer.anonymize import finbert_ner
from anonymizer.anonymize.config import (
    STRICT_ENTITIES,
    AnonymizerConfig,
    ConfigError,
    load_config,
)
from anonymizer.anonymize.engine import DocumentAnonymizer, _promote_corroborated_spacy
from anonymizer.anonymize.ner_meta import get_source, is_proposal, set_source
from anonymizer.cli import _META_COMMANDS, _build_config, _preprocess_argv, cmd_ner_bench
from anonymizer.models import LanguageDecision


def _build(**kwargs):
    base = dict(
        mode="strict",
        lang="fi",
        config=None,
        entities=None,
        score_threshold=None,
        include_dates=False,
        llm=False,
        llm_provider=None,
        llm_model=None,
        llm_chunk_chars=None,
        llm_chunk_overlap=None,
        redact_style=None,
        quiet=True,
    )
    base.update(kwargs)
    return _build_config(**base)


def _person_tokens():
    return [
        (0, 5, "B-PERSON", 0.91),
        (6, 14, "I-PERSON", 0.87),
        (15, 24, "B-FIBC", 0.99),
        (25, 28, "B-JON", 0.5),
    ]


def test_bio_person_pieces_become_one_span() -> None:
    spans = finbert_ner.spans_from_bio(_person_tokens())
    person = [span for span in spans if span[2] == "PERSON"]
    assert len(person) == 1
    start, end, kind, _score = person[0]
    assert (start, end, kind) == (0, 14, "PERSON")
    kinds = {span[2] for span in spans}
    assert kinds == {"PERSON", "FIBC", "JON"}


def test_window_break_does_not_glue_spans() -> None:
    tokens = [
        (0, 5, "B-PERSON", 0.9),
        (0, 0, "O", 0.0),
        (6, 14, "I-PERSON", 0.9),
    ]
    spans = finbert_ner.spans_from_bio(tokens)
    assert [(span[0], span[1]) for span in spans] == [(0, 5), (6, 14)]


def test_fibc_and_jon_are_not_redaction_types() -> None:
    assert "FIBC" not in STRICT_ENTITIES
    assert "JON" not in STRICT_ENTITIES
    assert "PRODUCT" not in STRICT_ENTITIES
    assert "DATE" not in STRICT_ENTITIES


def test_pipeline_merges_person_and_drops_structural_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = "Maija Korhonen 0737546-2 jon"
    monkeypatch.setattr(finbert_ner, "finbert_imports_ok", lambda: (True, "ok"))
    monkeypatch.setattr(finbert_ner, "predict_token_labels", lambda *_a, **_k: _person_tokens())
    hits = finbert_ner.finbert_entity_results(text, list(STRICT_ENTITIES))
    assert len(hits) == 1
    assert hits[0].entity_type == "PERSON"
    assert text[hits[0].start : hits[0].end] == "Maija Korhonen"
    assert hits[0].score == pytest.approx(0.75)
    assert get_source(hits[0]) == "finbert:fi"

    bench = finbert_ner.finbert_benchmark_spans(text)
    kinds = {hit.entity_type for hit in bench}
    assert "PERSON" in kinds
    assert "FIBC" in kinds
    assert "JON" in kinds


def test_loc_and_norp_maps(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "Helsinki Finnish"
    tokens = [
        (0, 8, "B-GPE", 0.8),
        (9, 16, "B-NORP", 0.7),
        (9, 16, "B-LOC", 0.6),
    ]
    monkeypatch.setattr(finbert_ner, "finbert_imports_ok", lambda: (True, "ok"))
    monkeypatch.setattr(finbert_ner, "predict_token_labels", lambda *_a, **_k: tokens)
    pipeline = finbert_ner.finbert_entity_results(text, ["LOCATION", "PERSON"])
    assert {hit.entity_type for hit in pipeline} == {"LOCATION"}
    assert any(text[hit.start : hit.end] == "Helsinki" for hit in pipeline)
    bench = {hit.entity_type for hit in finbert_ner.finbert_benchmark_spans(text)}
    assert "LOCATION" in bench
    assert "NRP" in bench


def test_common_finnish_token_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "Helsinki"
    monkeypatch.setattr(finbert_ner, "finbert_imports_ok", lambda: (True, "ok"))
    monkeypatch.setattr(
        finbert_ner,
        "predict_token_labels",
        lambda *_a, **_k: [(0, 8, "B-LOC", 0.9)],
    )
    monkeypatch.setattr(
        "anonymizer.anonymize.voikko_fi.is_common_finnish_word",
        lambda _word: True,
    )
    assert finbert_ner.finbert_entity_results(text, ["LOCATION"]) == []
    monkeypatch.setattr(
        "anonymizer.anonymize.voikko_fi.is_common_finnish_word",
        lambda _word: None,
    )
    kept = finbert_ner.finbert_entity_results(text, ["LOCATION"])
    assert len(kept) == 1


def test_default_backend_is_spacy(monkeypatch: pytest.MonkeyPatch) -> None:
    assert AnonymizerConfig().fi_ner_backend == "spacy"
    called = {"n": 0}

    def boom(*_a, **_k):
        called["n"] += 1
        raise AssertionError("finbert should stay unloaded")

    monkeypatch.setattr(finbert_ner, "finbert_entity_results", boom)
    decision = LanguageDecision(mode="forced", detected=["fi"], nlp_passes=["fi"], reason="test")
    DocumentAnonymizer(AnonymizerConfig(lang="fi")).analyze_text(
        "Hei.",
        language_decision=decision,
        report_phases=False,
    )
    assert called["n"] == 0


def test_missing_finbert_falls_back_to_spacy(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    seen: list[str] = []

    def fake_spacy(_text, lang, *_a, **_k):
        seen.append(lang)
        hit = RecognizerResult(entity_type="PERSON", start=0, end=5, score=0.75)
        set_source(hit, f"spacy:{lang}")
        return [hit]

    def boom(*_a, **_k):
        raise ImportError("transformers is not installed")

    monkeypatch.setattr("anonymizer.anonymize.engine._spacy_ner_results", fake_spacy)
    monkeypatch.setattr(finbert_ner, "finbert_entity_results", boom)
    decision = LanguageDecision(
        mode="forced", detected=["fi", "en"], nlp_passes=["fi", "en"], reason="test"
    )
    cfg = AnonymizerConfig(lang="fi", fi_ner_backend="finbert")
    with caplog.at_level(logging.WARNING):
        results, _decision = DocumentAnonymizer(cfg).analyze_text(
            "Maija was here.",
            language_decision=decision,
            report_phases=False,
        )
    assert seen == ["fi", "en"]
    assert any(get_source(hit) == "spacy:fi" for hit in results)
    assert any("using spaCy fi" in rec.message for rec in caplog.records)


def test_selected_finbert_skips_spacy_fi(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake_spacy(_text, lang, *_a, **_k):
        seen.append(lang)
        return []

    def fake_finbert(*_a, **_k):
        seen.append("finbert")
        hit = RecognizerResult(entity_type="PERSON", start=0, end=5, score=0.75)
        set_source(hit, "finbert:fi")
        return [hit]

    monkeypatch.setattr("anonymizer.anonymize.engine._spacy_ner_results", fake_spacy)
    monkeypatch.setattr(finbert_ner, "finbert_entity_results", fake_finbert)
    decision = LanguageDecision(
        mode="forced", detected=["en", "fi"], nlp_passes=["en", "fi"], reason="test"
    )
    results, _decision = DocumentAnonymizer(
        AnonymizerConfig(lang="en", fi_ner_backend="finbert")
    ).analyze_text(
        "Maija was here.",
        language_decision=decision,
        report_phases=False,
    )
    assert seen == ["en", "finbert"]
    assert any(get_source(hit) == "finbert:fi" for hit in results)


def test_finbert_soft_type_follows_spacy_rules() -> None:
    multi = "Maija Korhonen signed."
    hit = RecognizerResult(entity_type="PERSON", start=0, end=len("Maija Korhonen"), score=0.75)
    set_source(hit, "finbert:fi")
    promoted = _promote_corroborated_spacy(multi, [hit])
    assert is_proposal(promoted[0]) is False

    text = "The vendor met Zxqvlon yesterday about the draft."
    start = text.index("Zxqvlon")
    single = RecognizerResult(entity_type="PERSON", start=start, end=start + len("Zxqvlon"), score=0.75)
    set_source(single, "finbert:fi")
    proposed = _promote_corroborated_spacy(text, [single])
    assert is_proposal(proposed[0]) is True


def test_yaml_and_cli_backend(tmp_path: Path) -> None:
    path = tmp_path / "cfg.yaml"
    path.write_text(
        "fi_ner_backend: finbert\nfinbert_model: Kansallisarkisto/finbert-ner\n",
        encoding="utf-8",
    )
    loaded = load_config(path)
    assert loaded.fi_ner_backend == "finbert"
    assert loaded.finbert_model == "Kansallisarkisto/finbert-ner"
    assert _build(config=path).fi_ner_backend == "spacy"
    assert _build(config=path, fi_ner="finbert").fi_ner_backend == "finbert"
    assert _build(fi_ner="spacy").fi_ner_backend == "spacy"
    bad = tmp_path / "bad.yaml"
    bad.write_text("fi_ner_backend: bert\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(bad)


def test_pyproject_finbert_extra() -> None:
    text = Path("pyproject.toml").read_text(encoding="utf-8")
    assert "transformers>=4.51.3,<5.17.0" in text
    assert "torch>=2.5" in text


def test_offline_load_is_local_only(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, dict] = {}

    class _Tok:
        @staticmethod
        def from_pretrained(name, **kwargs):
            captured["tok"] = {"name": name, **kwargs}
            return object()

    class _Net:
        @staticmethod
        def from_pretrained(name, **kwargs):
            captured["net"] = {"name": name, **kwargs}
            return object()

    import sys
    import types

    fake = types.ModuleType("transformers")
    fake.AutoTokenizer = _Tok
    fake.AutoModelForTokenClassification = _Net
    monkeypatch.setitem(sys.modules, "transformers", fake)
    finbert_ner._LOADED.clear()
    finbert_ner._load_finbert("Kansallisarkisto/finbert-ner", offline=True)
    assert captured["tok"]["local_files_only"] is True
    assert captured["net"]["local_files_only"] is True
    assert captured["tok"]["name"] == "Kansallisarkisto/finbert-ner"
    assert captured["tok"]["trust_remote_code"] is False
    assert captured["net"]["trust_remote_code"] is False
    assert captured["net"]["use_safetensors"] is True
    assert "use_safetensors" not in captured["tok"]
    assert len(captured["tok"]["revision"]) == 40
    assert captured["net"]["revision"] == captured["tok"]["revision"]
    finbert_ner._LOADED.clear()
    with pytest.raises(ValueError):
        finbert_ner._load_finbert("org/not-a-known-model", offline=True)
    with pytest.raises(ValueError):
        finbert_ner._load_finbert("foo/../../../../tmp/x", offline=True)


def _force_finbert_imports(monkeypatch: pytest.MonkeyPatch, ok: bool, detail: str) -> None:
    monkeypatch.setattr(finbert_ner, "finbert_imports_ok", lambda: (ok, detail))


def test_ner_bench_prints_spacy_when_finbert_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _force_finbert_imports(
        monkeypatch,
        False,
        "transformers is not installed (pip install 'anonymizer[finbert]')",
    )
    sample = tmp_path / "note.md"
    sample.write_text("Maija Korhonen sopi asiasta.\n", encoding="utf-8")
    json_path = tmp_path / "bench.json"
    assert "ner-bench" in _META_COMMANDS
    with pytest.raises(SystemExit) as caught:
        cmd_ner_bench([str(sample), "--json", str(json_path)])
    assert caught.value.code == 0
    captured = capsys.readouterr()
    printed = captured.out + captured.err
    assert "spacy" in printed
    assert "finbert: unavailable:" in printed
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["finbert_error"]
    assert payload["files"][0]["backends"][0]["backend"] == "spacy"
    assert [row["backend"] for row in payload["files"][0]["backends"]] == ["spacy"]


def test_ner_bench_stubs_finbert_when_imports_succeed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Imports may succeed in a full extra install. Never call the Hub from tests."""
    _force_finbert_imports(monkeypatch, True, "transformers and torch import")

    def _spans(text: str, **_kwargs):
        return [
            RecognizerResult(entity_type="PERSON", start=0, end=5, score=0.75),
        ]

    monkeypatch.setattr(finbert_ner, "finbert_benchmark_spans", _spans)
    sample = tmp_path / "note.md"
    sample.write_text("Maija Korhonen sopi asiasta.\n", encoding="utf-8")
    json_path = tmp_path / "bench.json"
    with pytest.raises(SystemExit) as caught:
        cmd_ner_bench([str(sample), "--json", str(json_path)])
    assert caught.value.code == 0
    captured = capsys.readouterr()
    printed = captured.out + captured.err
    assert "finbert: unavailable:" not in printed
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["finbert_error"] is None
    backends = [row["backend"] for row in payload["files"][0]["backends"]]
    assert backends == ["spacy", "finbert"]
    finbert_row = payload["files"][0]["backends"][1]
    assert finbert_row["error"] is None
    assert finbert_row["spans"][0]["type"] == "PERSON"


def test_ner_bench_routes_as_meta_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _force_finbert_imports(
        monkeypatch,
        False,
        "transformers is not installed (pip install 'anonymizer[finbert]')",
    )
    sample = tmp_path / "note.md"
    sample.write_text("Hei Maija.\n", encoding="utf-8")
    with pytest.raises(SystemExit) as caught:
        _preprocess_argv(["anonymize", "ner-bench", str(sample)])
    assert caught.value.code == 0
    printed = capsys.readouterr()
    assert "finbert: unavailable:" in (printed.out + printed.err)


def test_default_bench_paths() -> None:
    assert finbert_ner.default_bench_paths() == [Path("samples/fi"), Path("samples/en")]


def test_finbert_status_is_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    imports_ok, import_detail = finbert_ner.finbert_imports_ok()
    ok, detail = finbert_ner.finbert_status()
    if imports_ok:
        assert ok is True
        assert detail == import_detail
    else:
        assert ok is False
        assert detail == f"optional — {import_detail}"

    monkeypatch.setattr(
        finbert_ner,
        "finbert_imports_ok",
        lambda: (False, "transformers is not installed (pip install 'anonymizer[finbert]')"),
    )
    ok, detail = finbert_ner.finbert_status()
    assert ok is False
    assert detail.startswith("optional — ")

    monkeypatch.setattr(
        finbert_ner,
        "finbert_imports_ok",
        lambda: (True, "transformers and torch import"),
    )
    ok, detail = finbert_ner.finbert_status()
    assert ok is True
    assert detail == "transformers and torch import"
