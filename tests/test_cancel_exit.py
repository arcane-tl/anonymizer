"""User cancel of review or save is not a failed anonymize.

Covers the CLI exit status, the Windows options-window decision, and the
Windows helper script. The Mac helper is covered in test_macos_run_anonymize.
"""

from __future__ import annotations

import inspect
import re
import sys
import types
from pathlib import Path

import pytest
from typer.testing import CliRunner

from anonymizer.anonymize.review import (
    USER_CANCEL_EXIT,
    batch_exit_code,
    format_done_line,
)
from anonymizer.cli import _preprocess_argv, app
from anonymizer.gui.app import (
    OptionsApp,
    batch_ui_action,
    classify_cli_exit,
)
from anonymizer.models import AnonymizeResult, LanguageDecision

REPO = Path(__file__).resolve().parents[1]
PS1 = REPO / "packaging" / "windows" / "run-anonymize.ps1"

runner = CliRunner()


def _invoke(args: list[str]):
    rewritten = _preprocess_argv(["anonymize", *args])
    assert rewritten is not None
    return runner.invoke(app, rewritten[1:])


def _blob(result) -> str:
    # CliRunner.output is already stdout + stderr. Adding them again doubles counts.
    if result.output:
        return result.output
    return (result.stdout or "") + (result.stderr or "")


def _fake_anonymize_blocks(self, blocks_text_list, lang_flag=None, progress=None):
    surface = "Ada Lovelace"
    mapping = {"[PERSON_1]": surface}
    anon = [block.replace(surface, "[PERSON_1]") for block in blocks_text_list]
    result = AnonymizeResult(
        anonymized_text="\n\n".join(anon),
        entity_counts={"PERSON": 1},
        mapping=dict(mapping),
        language=LanguageDecision(
            mode="forced",
            detected=["en"],
            nlp_passes=["en"],
            reason="test",
        ),
        mode=self.config.mode,
        redact_style=self.config.redact_style,
    )
    return anon, result


def _patch_review(monkeypatch: pytest.MonkeyPatch, window) -> None:
    """Skip the display check and drive the review window from ``window``."""
    monkeypatch.setattr(
        "anonymizer.cli.require_review_capable", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "anonymizer.cli.DocumentAnonymizer.anonymize_blocks",
        _fake_anonymize_blocks,
    )
    monkeypatch.setattr(
        "anonymizer.gui.review_window.display_available", lambda: True
    )
    monkeypatch.setattr(
        "anonymizer.gui.review_window.run_review_window", window
    )


def _write_note(path: Path) -> None:
    path.write_text("Hello Ada Lovelace.\n", encoding="utf-8")


def test_batch_exit_code_and_done_line():
    assert USER_CANCEL_EXIT == 130
    assert batch_exit_code(ok=1, cancelled=0, failed=0) == 0
    assert batch_exit_code(ok=0, cancelled=1, failed=0) == 130
    assert batch_exit_code(ok=2, cancelled=1, failed=0) == 0
    assert batch_exit_code(ok=1, cancelled=1, failed=1) == 1
    assert batch_exit_code(ok=0, cancelled=0, failed=2) == 1
    assert format_done_line(ok=0, cancelled=1, failed=0, mode="strict") == (
        "done: 0 ok, 1 cancelled (mode=strict)"
    )
    assert format_done_line(ok=1, cancelled=1, failed=0, mode="strict") == (
        "done: 1 ok, 1 cancelled (mode=strict)"
    )
    assert format_done_line(ok=0, cancelled=1, failed=1, mode="standard") == (
        "done: 0 ok, 1 cancelled, 1 failed (mode=standard)"
    )
    assert format_done_line(ok=0, cancelled=0, failed=1, mode="strict") == (
        "done: 0 ok, 1 failed (mode=strict)"
    )


def test_classify_cli_exit_and_gui_action():
    assert classify_cli_exit(0) == "ok"
    assert classify_cli_exit(130) == "cancelled"
    assert classify_cli_exit(1) == "failed"
    assert classify_cli_exit(2) == "failed"

    assert batch_ui_action(ok=0, cancelled=1, failed=0, has_outputs=False) == (
        "cancelled"
    )
    assert batch_ui_action(ok=1, cancelled=1, failed=0, has_outputs=True) == (
        "summary"
    )
    assert batch_ui_action(ok=0, cancelled=1, failed=1, has_outputs=False) == (
        "error"
    )
    assert batch_ui_action(ok=1, cancelled=0, failed=1, has_outputs=True) == (
        "summary"
    )
    assert batch_ui_action(ok=0, cancelled=0, failed=1, has_outputs=False) == (
        "error"
    )
    assert batch_ui_action(ok=1, cancelled=0, failed=0, has_outputs=False) == (
        "summary"
    )


def test_gui_cancel_is_not_the_error_dialog():
    review = inspect.getsource(OptionsApp._run_review_batch)
    start = inspect.getsource(OptionsApp._run_start)
    for src in (review, start):
        assert "classify_cli_exit" in src
        assert "batch_ui_action" in src
    cancel = review.split('action == "cancelled"', 1)[1].split("else:", 1)[0]
    assert "showinfo" in cancel
    assert "showerror" not in cancel
    assert "Something went wrong" not in cancel
    non_review_error = start.split('action == "error"', 1)[1].split(
        'action == "cancelled"', 1
    )[0]
    assert "Something went wrong" in non_review_error
    non_review_cancel = start.split('action == "cancelled"', 1)[1].split(
        "_open_summary", 1
    )[0]
    assert "showinfo" in non_review_cancel
    assert "Something went wrong" not in non_review_cancel
    assert "showerror" not in non_review_cancel


def test_windows_helper_treats_130_as_cancel():
    text = PS1.read_text(encoding="utf-8")
    match = re.search(
        r"elseif\s*\(\$rc\s*-eq\s*130\)\s*\{(?P<body>.*?)\n\s*\}",
        text,
        re.S,
    )
    assert match, "run-anonymize.ps1 must branch on exit 130"
    body = match.group("body")
    assert "anonymize failed" not in body
    assert "$cancelled++" in body
    assert "exit 130" in text
    assert "RESULT:cancelled" in text
    assert "error: anonymize failed" in text
    assert "exit 1" in text
    # The historical all-success line is unchanged.
    assert 'done: $ok file(s) ok (mode=$mode)' in text
    assert 'done: $ok ok, $fail failed (mode=$mode)' in text


def test_cli_review_window_cancel_single_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    def window(session, **kwargs):
        return None

    _patch_review(monkeypatch, window)
    src = tmp_path / "note.txt"
    _write_note(src)
    result = _invoke([str(src), "--review-window", "-q", "--lang", "en"])
    blob = _blob(result)
    assert result.exit_code == 130, blob
    assert "Review cancelled" in blob
    assert "no file written" in blob
    assert "Anonymize failed" not in blob
    assert "error: anonymize failed" not in blob
    assert "failed" not in blob.lower()
    assert not (tmp_path / "note.anonymized.md").exists()


def test_cli_review_window_cancel_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    def window(session, **kwargs):
        return None

    _patch_review(monkeypatch, window)
    folder = tmp_path / "docs"
    folder.mkdir()
    _write_note(folder / "a.txt")
    _write_note(folder / "b.txt")
    result = _invoke([str(folder), "--review-window", "-q", "--lang", "en"])
    blob = _blob(result)
    assert result.exit_code == 130, blob
    assert blob.count("Review cancelled") == 2
    assert format_done_line(ok=0, cancelled=2, failed=0, mode="strict") in blob
    assert "Anonymize failed" not in blob
    assert "error: anonymize failed" not in blob
    assert not list(folder.glob("*.anonymized.md"))


def test_cli_review_window_cancel_then_save(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    def window(session, **kwargs):
        label = kwargs.get("file_label") or ""
        if label.startswith("drop.txt"):
            return None
        return session

    _patch_review(monkeypatch, window)
    folder = tmp_path / "docs"
    folder.mkdir()
    _write_note(folder / "drop.txt")
    _write_note(folder / "keep.txt")
    result = _invoke([str(folder), "--review-window", "-q", "--lang", "en"])
    blob = _blob(result)
    assert result.exit_code == 0, blob
    assert "Review cancelled" in blob
    assert format_done_line(ok=1, cancelled=1, failed=0, mode="strict") in blob
    assert "Anonymize failed" not in blob
    assert "error: anonymize failed" not in blob
    assert not (folder / "drop.anonymized.md").exists()
    kept = (folder / "keep.anonymized.md").read_text(encoding="utf-8")
    assert "[PERSON_1]" in kept
    assert "Ada Lovelace" not in kept


def test_cli_review_window_error_is_still_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    def window(session, **kwargs):
        raise RuntimeError("tk exploded")

    _patch_review(monkeypatch, window)
    src = tmp_path / "note.txt"
    _write_note(src)
    result = _invoke([str(src), "--review-window", "-q", "--lang", "en"])
    blob = _blob(result)
    assert result.exit_code == 1, blob
    assert result.exit_code != 130
    assert "review window failed" in blob
    assert "Review cancelled" not in blob
    assert "RESULT:cancelled" not in blob
    assert not (tmp_path / "note.anonymized.md").exists()


def test_cli_directory_cancel_and_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    def window(session, **kwargs):
        label = kwargs.get("file_label") or ""
        if label.startswith("bad.txt"):
            raise RuntimeError("tk exploded")
        return None

    _patch_review(monkeypatch, window)
    folder = tmp_path / "docs"
    folder.mkdir()
    _write_note(folder / "a.txt")
    _write_note(folder / "bad.txt")
    result = _invoke([str(folder), "--review-window", "-q", "--lang", "en"])
    blob = _blob(result)
    assert result.exit_code == 1, blob
    assert "Review cancelled" in blob
    assert "review window failed" in blob
    assert format_done_line(ok=0, cancelled=1, failed=1, mode="strict") in blob
    assert "error: anonymize failed" not in blob
    assert not list(folder.glob("*.anonymized.md"))


def test_cli_terminal_review_cancel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setattr(
        "anonymizer.cli.require_review_capable", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "anonymizer.cli.DocumentAnonymizer.anonymize_blocks",
        _fake_anonymize_blocks,
    )

    class _Box:
        def ask(self):
            return None

    fake_q = types.SimpleNamespace(
        checkbox=lambda *a, **k: _Box(),
        Choice=lambda **k: types.SimpleNamespace(**k),
        Style=lambda *a, **k: None,
    )
    monkeypatch.setitem(sys.modules, "questionary", fake_q)
    src = tmp_path / "note.txt"
    _write_note(src)
    result = _invoke([str(src), "--review", "-q", "--lang", "en"])
    blob = _blob(result)
    assert result.exit_code == 130, blob
    assert "Aborted" in blob or "cancelled" in blob.lower()
    assert "no file written" in blob
    assert "Anonymize failed" not in blob
    assert "error: anonymize failed" not in blob
    assert not (tmp_path / "note.anonymized.md").exists()


def test_cli_engine_error_still_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    def boom(self, *args, **kwargs):
        raise RuntimeError("model missing")

    monkeypatch.setattr(
        "anonymizer.cli.DocumentAnonymizer.anonymize_blocks", boom
    )
    src = tmp_path / "note.txt"
    _write_note(src)
    result = _invoke([str(src), "-q", "--lang", "en"])
    blob = _blob(result)
    assert result.exit_code == 1, blob
    assert "Anonymize failed" in blob
    assert "cancelled" not in blob.lower()
    assert "error: anonymize failed" not in blob
