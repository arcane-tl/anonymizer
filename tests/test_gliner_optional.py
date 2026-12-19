"""Optional ONNX GLiNER stays off, fails soft, and cannot outrank spaCy."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from presidio_analyzer import RecognizerResult

from anonymizer.anonymize import gliner_ner
from anonymizer.anonymize.config import (
    AnonymizerConfig,
    ConfigError,
    load_config,
)
from anonymizer.anonymize.debug_log import format_sources_chip
from anonymizer.anonymize.engine import (
    DocumentAnonymizer,
    _apply_gliner_policy,
    _mark_gliner_agreement,
    _merge_results,
    _promote_corroborated_spacy,
)
from anonymizer.anonymize.hf_models import split_model_id
from anonymizer.anonymize.ner_meta import (
    META_GLINER_AGREE,
    META_GLINER_ALIAS,
    META_GLINER_RAW,
    get_meta,
    get_source,
    is_proposal,
    set_meta,
    set_source,
)
from anonymizer.cli import _build_config
from anonymizer.models import LanguageDecision


def _cfg(**overrides) -> AnonymizerConfig:
    cfg = AnonymizerConfig(lang="en")
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _build(**kwargs):
    base = dict(
        mode="strict",
        lang="en",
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


def _hit(entity_type: str, start: int, end: int, score: float, source: str) -> RecognizerResult:
    hit = RecognizerResult(
        entity_type=entity_type, start=start, end=end, score=score
    )
    set_source(hit, source)
    return hit


def test_pyproject_gliner_extra() -> None:
    text = Path("pyproject.toml").read_text(encoding="utf-8")
    assert 'presidio-analyzer[gliner]>=2.2.366' in text
    assert "onnx>=1.16" in text


def test_default_config_does_not_import_gliner(monkeypatch: pytest.MonkeyPatch) -> None:
    imported: list[str] = []
    real_import = __import__("builtins").__import__

    def tracking(name, *args, **kwargs):
        if name == "gliner" or name.startswith("gliner."):
            imported.append(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", tracking)
    decision = LanguageDecision(mode="forced", detected=["en"], nlp_passes=["en"], reason="test")
    results, _decision = DocumentAnonymizer(_cfg(use_gliner=False)).analyze_text(
        "Hello.",
        language_decision=decision,
        report_phases=False,
    )
    assert imported == []
    assert all(get_source(hit) != "gliner" for hit in results)
    assert AnonymizerConfig().use_gliner is False


def test_import_error_and_analyze_failure_return_empty(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        gliner_ner,
        "_imports_ok",
        lambda: (False, "gliner is not installed (pip install 'anonymizer[gliner]')"),
    )
    with caplog.at_level(logging.WARNING):
        empty = gliner_ner.gliner_entity_results("Maija Korhonen", ["PERSON"])
    assert empty == []
    assert any("skipped" in rec.message.lower() for rec in caplog.records)

    caplog.clear()

    class Boom:
        def analyze(self, text, entities=None):
            raise RuntimeError("onnx blew up")

    monkeypatch.setattr(gliner_ner, "_imports_ok", lambda: (True, "ok"))
    monkeypatch.setattr(gliner_ner, "resolve_gliner_model", lambda *a, **k: "/tmp/gliner")
    monkeypatch.setattr(gliner_ner, "_load_recognizer", lambda *a, **k: Boom())
    with caplog.at_level(logging.WARNING):
        failed = gliner_ner.gliner_entity_results("Maija Korhonen", ["PERSON"])
    assert failed == []
    assert any("onnx blew up" in rec.message for rec in caplog.records)


def test_hetu_survives_when_gliner_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a, **_k):
        raise RuntimeError("gliner down")

    monkeypatch.setattr(gliner_ner, "gliner_entity_results", boom)
    text = "Henkilötunnus 131052-308T."
    decision = LanguageDecision(mode="forced", detected=["fi"], nlp_passes=["fi"], reason="test")
    results, _decision = DocumentAnonymizer(_cfg(use_gliner=True, lang="fi")).analyze_text(
        text,
        language_decision=decision,
        report_phases=False,
    )
    assert any(hit.entity_type == "FI_HETU" and "131052-308T" in text[hit.start : hit.end] for hit in results)


def test_fake_spans_are_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "The vendor met Zxqvlon yesterday."
    start = text.index("Zxqvlon")

    class Fake:
        def analyze(self, body, entities=None):
            return [
                RecognizerResult(
                    entity_type="PERSON",
                    start=start,
                    end=start + len("Zxqvlon"),
                    score=0.91,
                ),
                RecognizerResult(
                    entity_type="PHONE_NUMBER",
                    start=0,
                    end=3,
                    score=0.99,
                ),
            ]

    monkeypatch.setattr(gliner_ner, "_imports_ok", lambda: (True, "ok"))
    monkeypatch.setattr(gliner_ner, "resolve_gliner_model", lambda *a, **k: "/tmp/gliner")
    monkeypatch.setattr(gliner_ner, "_load_recognizer", lambda *a, **k: Fake())
    hits = gliner_ner.gliner_entity_results(text, ["PERSON", "ORG", "LOCATION"])
    assert len(hits) == 1
    assert hits[0].score == pytest.approx(0.74)
    assert get_meta(hits[0], META_GLINER_RAW) == pytest.approx(0.91)
    assert get_source(hits[0]) == "gliner"


def test_agreement_before_merge_promotes_spacy_and_proposes_gliner_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = "The vendor met Zxqvlon yesterday about the draft. Also Qalvind arrived."
    z_start = text.index("Zxqvlon")
    q_start = text.index("Qalvind")
    decision = LanguageDecision(mode="forced", detected=["en"], nlp_passes=["en"], reason="test")
    seen: dict[str, bool] = {}

    def fake_spacy(*_a, **_k):
        hit = _hit("PERSON", z_start, z_start + len("Zxqvlon"), 0.75, "spacy:en")
        set_meta(hit, anonymizer_pos=["PROPN"], anonymizer_single_token=True)
        return [hit]

    def fake_gliner(*_a, **_k):
        agreed = _hit("PERSON", z_start, z_start + len("Zxqvlon"), 0.91, "gliner")
        set_meta(agreed, **{META_GLINER_RAW: 0.91})
        agreed.score = 0.74
        only = _hit("PERSON", q_start, q_start + len("Qalvind"), 0.88, "gliner")
        set_meta(only, **{META_GLINER_RAW: 0.88})
        only.score = 0.74
        return [agreed, only]

    real_merge = _merge_results

    def spy_merge(results, registry=None):
        for hit in results:
            if get_source(hit).startswith("spacy:") and text[hit.start : hit.end] == "Zxqvlon":
                seen["agree_before_merge"] = bool(get_meta(hit, META_GLINER_AGREE))
                seen["gliner_still_present"] = any(
                    get_source(other) == "gliner" and text[other.start : other.end] == "Zxqvlon"
                    for other in results
                )
        return real_merge(results, registry)

    monkeypatch.setattr(
        "anonymizer.anonymize.engine._spacy_ner_results",
        fake_spacy,
    )
    monkeypatch.setattr(gliner_ner, "gliner_entity_results", fake_gliner)
    monkeypatch.setattr("anonymizer.anonymize.engine._merge_results", spy_merge)

    results, _decision = DocumentAnonymizer(
        _cfg(use_gliner=True, gliner_auto_redact="corroborate")
    ).analyze_text(text, language_decision=decision, report_phases=False)

    assert seen.get("agree_before_merge") is True
    assert seen.get("gliner_still_present") is True
    spacy_hits = [
        hit
        for hit in results
        if text[hit.start : hit.end] == "Zxqvlon" and get_source(hit).startswith("spacy:")
    ]
    assert len(spacy_hits) == 1
    assert spacy_hits[0].score == pytest.approx(0.75)
    assert is_proposal(spacy_hits[0]) is False
    gliner_only = [hit for hit in results if text[hit.start : hit.end] == "Qalvind"]
    assert len(gliner_only) == 1
    assert get_source(gliner_only[0]) == "gliner"
    assert is_proposal(gliner_only[0]) is True
    assert gliner_only[0].score == pytest.approx(0.55)


def test_low_raw_score_does_not_agree() -> None:
    text = "Zxqvlon left."
    spacy_hit = _hit("PERSON", 0, len("Zxqvlon"), 0.75, "spacy:en")
    gliner_hit = _hit("PERSON", 0, len("Zxqvlon"), 0.4, "gliner")
    set_meta(gliner_hit, **{META_GLINER_RAW: 0.4})
    _mark_gliner_agreement(text, [spacy_hit, gliner_hit])
    assert get_meta(spacy_hit, META_GLINER_AGREE) is None
    merged = _merge_results([spacy_hit, gliner_hit])
    promoted = _promote_corroborated_spacy(text, merged)
    assert is_proposal(promoted[0]) is True


def test_pattern_overlap_keeps_gliner_auto() -> None:
    text = "Qalvind called. Qalvind again."
    first = text.index("Qalvind")
    second = text.index("Qalvind", first + 1)
    gliner_hit = _hit("PERSON", first, first + len("Qalvind"), 0.74, "gliner")
    denylist = _hit("PERSON", second, second + len("Qalvind"), 1.0, "denylist")
    decided = _apply_gliner_policy(text, [gliner_hit, denylist], auto_mode="corroborate")
    assert is_proposal(decided[0]) is False
    neural = _hit("PERSON", second, second + len("Qalvind"), 0.82, "llm")
    blocked = _apply_gliner_policy(text, [gliner_hit, neural], auto_mode="corroborate")
    assert is_proposal(blocked[0]) is True


def test_gliner_modes_always_and_never() -> None:
    text = "Qalvind"
    hit = _hit("PERSON", 0, len(text), 0.74, "gliner")
    always = _apply_gliner_policy(text, [hit], auto_mode="always")
    assert is_proposal(always[0]) is False
    hit2 = _hit("PERSON", 0, len(text), 0.74, "gliner")
    never = _apply_gliner_policy(text, [hit2], auto_mode="never")
    assert is_proposal(never[0]) is True
    assert never[0].score == pytest.approx(0.55)


def test_yaml_enables_gliner_and_flag_overrides(tmp_path: Path) -> None:
    path = tmp_path / "cfg.yaml"
    path.write_text(
        "use_gliner: true\ngliner_threshold: 0.62\ngliner_auto_redact: never\n",
        encoding="utf-8",
    )
    loaded = load_config(path)
    assert loaded.use_gliner is True
    assert loaded.gliner_threshold == pytest.approx(0.62)
    assert loaded.gliner_auto_redact == "never"
    assert loaded.gliner_model == gliner_ner.DEFAULT_GLINER_MODEL

    from_yaml = _build(config=path)
    assert from_yaml.use_gliner is False
    forced_off = _build(config=path, gliner=False)
    assert forced_off.use_gliner is False
    forced_on = _build(gliner=True)
    assert forced_on.use_gliner is True
    from_flag = _build(config=path, gliner=True)
    assert from_flag.use_gliner is True

    bad = tmp_path / "bad.yaml"
    bad.write_text("gliner_auto_redact: maybe\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(bad)


def test_offline_does_not_export(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache = tmp_path / "missing"
    called = {"n": 0}

    def boom(*_a, **_k):
        called["n"] += 1
        raise AssertionError("prepare_gliner_onnx must not run offline")

    monkeypatch.setattr(gliner_ner, "gliner_cache_dir", lambda _model: cache)
    monkeypatch.setattr(gliner_ner, "prepare_gliner_onnx", boom)
    assert gliner_ner.resolve_gliner_model("urchade/gliner_multi_pii-v1", offline=True) is None
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    assert gliner_ner.resolve_gliner_model("urchade/gliner_multi_pii-v1", offline=False) is None
    assert called["n"] == 0

    ready = tmp_path / "ready"
    ready.mkdir()
    (ready / "model.onnx").write_bytes(b"onnx")
    (ready / "gliner_config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(gliner_ner, "gliner_cache_dir", lambda _model: ready)
    assert (
        gliner_ner.resolve_gliner_model("urchade/gliner_multi_pii-v1", offline=True)
        == str(ready)
    )
    assert called["n"] == 0


def test_finnish_common_word_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "anonymizer.anonymize.voikko_fi.is_common_finnish_word",
        lambda _word: True,
    )
    assert gliner_ner._keep_surface("Helsinki", 0, 8, "LOCATION", finnish_pass=True) is False
    assert gliner_ner._keep_surface("Maija Korhonen", 0, 14, "PERSON", finnish_pass=True) is True
    monkeypatch.setattr(
        "anonymizer.anonymize.voikko_fi.is_common_finnish_word",
        lambda _word: None,
    )
    assert gliner_ner._keep_surface("Helsinki", 0, 8, "LOCATION", finnish_pass=True) is True


def test_sv_pass_skips_gliner(monkeypatch: pytest.MonkeyPatch) -> None:
    called = {"n": 0}

    def boom(*_a, **_k):
        called["n"] += 1
        return []

    monkeypatch.setattr(gliner_ner, "gliner_entity_results", boom)
    decision = LanguageDecision(mode="forced", detected=["sv"], nlp_passes=["sv"], reason="test")
    DocumentAnonymizer(_cfg(use_gliner=True, lang="sv")).analyze_text(
        "Hej.",
        language_decision=decision,
        report_phases=False,
    )
    assert called["n"] == 0


def test_source_chip_label() -> None:
    assert format_sources_chip(["gliner"]) == "GLiNER"


def test_gliner_status_is_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    imports_ok, _import_detail = gliner_ner._imports_ok()
    ok, detail = gliner_ner.gliner_status()
    weights_ready = imports_ok and gliner_ner._onnx_ready(
        gliner_ner.gliner_cache_dir(gliner_ner.DEFAULT_GLINER_MODEL)
    )
    if weights_ready:
        assert ok is True
        assert Path(detail).name
    else:
        assert ok is False
        assert detail.startswith("optional")

    monkeypatch.setattr(
        gliner_ner,
        "_imports_ok",
        lambda: (False, "gliner is not installed (pip install 'anonymizer[gliner]')"),
    )
    ok, detail = gliner_ner.gliner_status()
    assert ok is False
    assert detail.startswith("optional — ")

    monkeypatch.setattr(gliner_ner, "_imports_ok", lambda: (True, "gliner and onnxruntime import"))
    monkeypatch.setattr(gliner_ner, "_onnx_ready", lambda _directory: False)
    ok, detail = gliner_ner.gliner_status()
    assert ok is False
    assert detail.startswith("optional — ")
    assert "not prepared" in detail


def test_gliner_alias_does_not_corroborate_its_source() -> None:
    text = "Jane Smith signed the copy."
    end = text.index(" signed")
    gliner_hit = _hit("PERSON", 0, end, 0.74, "gliner")
    derived = _hit("PERSON", 0, end, 0.9, "person_alias")
    set_meta(derived, **{META_GLINER_ALIAS: True})
    decided = _apply_gliner_policy(text, [gliner_hit, derived], auto_mode="corroborate")
    assert is_proposal(decided[0]) is True

    real = _hit("PERSON", 0, end, 0.9, "person_alias")
    gliner_hit = _hit("PERSON", 0, end, 0.74, "gliner")
    kept = _apply_gliner_policy(text, [gliner_hit, real], auto_mode="corroborate")
    assert is_proposal(kept[0]) is False


def test_uncorroborated_gliner_hit_does_not_self_promote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = "Jane Smith signed the copy. Jane called later."
    start = text.index("Jane Smith")
    end = start + len("Jane Smith")
    hit = _hit("PERSON", start, end, 0.9, "gliner")
    set_meta(hit, **{META_GLINER_RAW: 0.9})
    monkeypatch.setattr(
        "anonymizer.anonymize.engine._spacy_ner_results",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(
        "anonymizer.anonymize.gliner_ner.gliner_entity_results",
        lambda *_args, **_kwargs: [hit],
    )
    results, _decision = DocumentAnonymizer(
        _cfg(use_gliner=True, lang="en")
    ).analyze_text(text, lang_flag="en", report_phases=False)
    gliner_hits = [item for item in results if get_source(item) == "gliner"]
    assert len(gliner_hits) == 1
    assert is_proposal(gliner_hits[0]) is True
    assert not any(get_source(item) == "person_alias" for item in results)


def test_gliner_cache_dir_rejects_traversal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    before = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}
    with pytest.raises(ValueError):
        gliner_ner.gliner_cache_dir("foo/../../../../tmp/x")
    with pytest.raises(ValueError):
        gliner_ner.resolve_gliner_model("foo/../../../../tmp/x", offline=False)
    with pytest.raises(ValueError):
        gliner_ner.prepare_gliner_onnx(
            "urchade/gliner_multi_pii-v1",
            tmp_path / "outside",
        )
    after = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}
    assert after == before
    assert not (tmp_path / "outside").exists()


def test_remote_model_ids_must_be_pinned() -> None:
    repo, revision = split_model_id("urchade/gliner_multi_pii-v1")
    assert repo == "urchade/gliner_multi_pii-v1"
    assert len(revision) == 40
    pinned = "a" * 40
    assert split_model_id(f"other/model@{pinned}") == ("other/model", pinned)
    for bad in (
        "org/not-pinned",
        "foo/../../../../tmp/x",
        "/tmp/model",
        "http://example.com/org/name",
        "org/name@abc",
        "org/name/" + ("A" * 40),
        "a/b/c",
    ):
        with pytest.raises(ValueError):
            split_model_id(bad)


def test_prepare_pins_revision_without_remote_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    import types

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    captured: dict[str, object] = {}

    class _Model:
        def export_to_onnx(self, dest: Path) -> None:
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "model.onnx").write_bytes(b"onnx")
            (dest / "gliner_config.json").write_text("{}", encoding="utf-8")

    class _GLiNER:
        @staticmethod
        def from_pretrained(name, **kwargs):
            captured["name"] = name
            captured["kwargs"] = kwargs
            return _Model()

    fake = types.ModuleType("gliner")
    fake.GLiNER = _GLiNER
    monkeypatch.setitem(sys.modules, "gliner", fake)
    dest = gliner_ner.gliner_cache_dir(gliner_ner.DEFAULT_GLINER_MODEL)
    gliner_ner.prepare_gliner_onnx(gliner_ner.DEFAULT_GLINER_MODEL, dest)
    assert captured["name"] == "urchade/gliner_multi_pii-v1"
    kwargs = captured["kwargs"]
    assert isinstance(kwargs, dict)
    assert len(str(kwargs["revision"])) == 40
    assert "trust_remote_code" not in kwargs
    assert "use_safetensors" not in kwargs
    assert (dest / "model.onnx").is_file()
