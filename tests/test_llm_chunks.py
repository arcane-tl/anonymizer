"""LLM chunking: the whole document is sent, spans map back, overlaps collapse."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from anonymizer.anonymize.config import AnonymizerConfig, ConfigError, load_config
from anonymizer.anonymize.llm import (
    DEFAULT_OLLAMA_MODEL,
    DEFAULT_XAI_MODEL,
    chunk_text,
    dedupe_llm_results,
    llm_entity_results,
    resolve_llm_model,
)
from anonymizer.anonymize.ner_meta import get_source
from presidio_analyzer import RecognizerResult


def test_short_text_is_one_full_chunk() -> None:
    text = "Hello Maija."
    chunks = chunk_text(text)
    assert len(chunks) == 1
    assert chunks[0].start == 0
    assert chunks[0].end == len(text)
    assert chunks[0].text == text


def test_chunks_cover_document_within_budget() -> None:
    text = ("Alpha sentence. " * 800) + "\n\n" + ("Beta line\n" * 400)
    chunks = chunk_text(text, max_chars=12000, overlap=400)
    assert chunks[0].start == 0
    assert chunks[-1].end == len(text)
    covered_to = 0
    for chunk in chunks:
        assert chunk.end - chunk.start <= 12000
        assert chunk.text == text[chunk.start : chunk.end]
        assert chunk.start <= covered_to
        covered_to = max(covered_to, chunk.end)
    assert covered_to == len(text)


def test_paragraph_past_budget_is_included(monkeypatch: pytest.MonkeyPatch) -> None:
    name = "Sanna Testinen"
    text = ("word " * 2400) + "\n\n" + f"{name} lives here."
    assert len(text) > 12000
    seen: list[bool] = []

    def fake(prompt: str, model: str, base_url: str) -> str:
        del model, base_url
        seen.append(name in prompt)
        if name in prompt:
            return json.dumps([{"type": "PERSON", "text": name}])
        return "[]"

    monkeypatch.setattr("anonymizer.anonymize.llm._call_ollama", fake)
    hits = llm_entity_results(text, ["PERSON"], provider="ollama", model="gemma4:e4b")
    assert any(seen)
    assert len(hits) == 1
    assert hits[0].start > 12000
    assert text[hits[0].start : hits[0].end] == name
    assert hits[0].score == 0.82
    assert get_source(hits[0]) == "llm"


def test_name_straddling_hard_cut_maps_to_document_offset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = "Maija Korhonen"
    text = ("A" * 11990) + name + ("B" * 50)
    assert text.find(name) == 11990

    def fake(prompt: str, model: str, base_url: str) -> str:
        del model, base_url
        if name in prompt:
            return json.dumps([{"type": "PERSON", "text": name}])
        return "[]"

    monkeypatch.setattr("anonymizer.anonymize.llm._call_ollama", fake)
    hits = llm_entity_results(
        text, ["PERSON"], provider="ollama", model="gemma4:e4b", chunk_overlap=400
    )
    assert len(hits) == 1
    assert hits[0].start == 11990
    assert text[hits[0].start : hits[0].end] == name
    assert hits[0].score == 0.82


def test_overlap_duplicate_collapses_to_one_span(monkeypatch: pytest.MonkeyPatch) -> None:
    name = "Sanna Testinen"
    text = ("A" * 11700) + " " + name + " " + ("B" * 2000)
    saw = 0

    def fake(prompt: str, model: str, base_url: str) -> str:
        nonlocal saw
        del model, base_url
        if name in prompt:
            saw += 1
            return json.dumps([{"type": "PERSON", "text": name}])
        return "[]"

    monkeypatch.setattr("anonymizer.anonymize.llm._call_ollama", fake)
    hits = llm_entity_results(text, ["PERSON"], provider="ollama")
    assert saw >= 2
    assert len(hits) == 1
    assert text[hits[0].start : hits[0].end] == name


def test_longer_span_wins_over_contained_partial() -> None:
    text = "xx Maija Korhonen yy"
    full_at = text.index("Maija Korhonen")
    partial_at = text.index("Maija")
    results = [
        RecognizerResult(entity_type="PERSON", start=partial_at, end=partial_at + 5, score=0.82),
        RecognizerResult(
            entity_type="PERSON",
            start=full_at,
            end=full_at + len("Maija Korhonen"),
            score=0.82,
        ),
    ]
    kept = dedupe_llm_results(text, results)
    assert len(kept) == 1
    assert text[kept[0].start : kept[0].end] == "Maija Korhonen"


def test_broken_json_chunk_does_not_drop_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = "Sanna Testinen"
    text = ("word " * 2400) + "\n\n" + f"{name} lives here."
    state = {"n": 0}

    def fake(prompt: str, model: str, base_url: str) -> str:
        del model, base_url
        state["n"] += 1
        if state["n"] == 1:
            return "not json at all"
        if name in prompt:
            return json.dumps([{"type": "PERSON", "text": name}])
        return "[]"

    monkeypatch.setattr("anonymizer.anonymize.llm._call_ollama", fake)
    hits = llm_entity_results(text, ["PERSON"], provider="ollama")
    assert state["n"] >= 2
    assert len(hits) == 1
    assert text[hits[0].start : hits[0].end] == name


def test_chunk_exception_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    name = "Sanna Testinen"
    text = ("word " * 2400) + "\n\n" + f"{name} lives here."
    state = {"n": 0}

    def fake(prompt: str, model: str, base_url: str) -> str:
        del model, base_url
        state["n"] += 1
        if state["n"] == 1:
            raise TimeoutError("timed out")
        if name in prompt:
            return json.dumps([{"type": "PERSON", "text": name}])
        return "[]"

    monkeypatch.setattr("anonymizer.anonymize.llm._call_ollama", fake)
    hits = llm_entity_results(text, ["PERSON"], provider="ollama")
    assert len(hits) == 1
    assert text[hits[0].start : hits[0].end] == name


def test_yaml_loads_chunk_settings(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "llm_model: gemma4:12b\nllm_chunk_chars: 8000\nllm_chunk_overlap: 200\n",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.llm_model == "gemma4:12b"
    assert cfg.llm_chunk_chars == 8000
    assert cfg.llm_chunk_overlap == 200


def test_yaml_rejects_bad_chunk_settings(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("llm_chunk_chars: 500\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)
    path.write_text("llm_chunk_overlap: 12000\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)
    path.write_text("llm_chunk_chars: 12000\nllm_chunk_overlap: 8000\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)
    path.write_text("llm_chunk_chars: 12000\nllm_chunk_overlap: 6000\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_overlap_is_kept_when_the_snap_is_short() -> None:
    """A cut in the back half must not drop the overlap on the floor."""
    from anonymizer.anonymize.llm import chunk_text

    text = ("A" * 500) + "\n\n" + ("B" * 2000)
    chunks = chunk_text(text, max_chars=1000, overlap=800)
    assert len(chunks) >= 2
    assert chunks[1].start < chunks[0].end
    assert chunks[0].end - chunks[1].start >= 1
    for earlier, later in zip(chunks, chunks[1:]):
        assert later.start > earlier.start
        if later.start < earlier.end:
            assert earlier.end - later.start >= 1


def test_ollama_default_is_gemma4_e4b(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANONYMIZER_LLM_MODEL", raising=False)
    seen: dict[str, str] = {}

    def fake(prompt: str, model: str, base_url: str) -> str:
        del prompt, base_url
        seen["model"] = model
        return "[]"

    monkeypatch.setattr("anonymizer.anonymize.llm._call_ollama", fake)
    llm_entity_results("Hello Maija.", ["PERSON"], provider="ollama", model=None)
    assert seen["model"] == "gemma4:e4b"
    assert DEFAULT_OLLAMA_MODEL == "gemma4:e4b"


def test_env_and_explicit_model_override_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANONYMIZER_LLM_MODEL", "gemma4:12b")
    assert resolve_llm_model("ollama", None) == "gemma4:12b"
    assert resolve_llm_model("ollama", "gemma4:e4b") == "gemma4:e4b"
    seen: dict[str, str] = {}

    def fake(prompt: str, model: str, base_url: str) -> str:
        del prompt, base_url
        seen["model"] = model
        return "[]"

    monkeypatch.setattr("anonymizer.anonymize.llm._call_ollama", fake)
    llm_entity_results("Hello Maija.", ["PERSON"], provider="ollama", model="gemma4:12b")
    assert seen["model"] == "gemma4:12b"


def test_xai_default_stays_grok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANONYMIZER_LLM_MODEL", raising=False)
    seen: dict[str, str] = {}

    def fake(prompt: str, model: str) -> str:
        del prompt
        seen["model"] = model
        return "[]"

    monkeypatch.setattr("anonymizer.anonymize.llm._call_xai", fake)
    llm_entity_results("Hello Maija.", ["PERSON"], provider="xai", model=None)
    assert seen["model"] == "grok-4.5"
    assert DEFAULT_XAI_MODEL == "grok-4.5"


def test_default_chunk_fields() -> None:
    cfg = AnonymizerConfig()
    assert cfg.llm_chunk_chars == 12000
    assert cfg.llm_chunk_overlap == 400
