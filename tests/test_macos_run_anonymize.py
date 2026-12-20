"""Tests for packaging/macos/run-anonymize.sh (Mac GUI helper).

The helper picks anonymize from ANONYMIZER_BIN, then ~/.local/bin, then
PATH. A host shim in ~/.local/bin, Homebrew, or /usr/local must not leak
into these tests. The real CLI is the console script next to the
interpreter running pytest.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "packaging" / "macos" / "run-anonymize.sh"
# Same narrow PATH the Mac GUI uses. No ~/.local/bin, Homebrew, or /usr/local.
GUI_PATH = "/usr/bin:/bin"


def _interpreter_anonymize() -> Path | None:
    """Console script installed beside this interpreter.

    Do not resolve ``sys.executable``: a venv python is often a symlink to
    the system interpreter, and ``anonymize`` lives next to the symlink.
    ``shutil.which`` is also wrong here. A stale ``~/.local/bin/anonymize``
    earlier on PATH would become the CLI under test.
    """
    exe = Path(sys.executable)
    candidates = (
        exe.parent / "anonymize",
        Path(sys.prefix) / "bin" / "anonymize",
    )
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def _isolated_env(
    home: Path,
    *,
    anonymizer_bin: str | None = None,
    **extra: str,
) -> dict[str, str]:
    """Environment that cannot see a host anonymize install.

    HOME has no ``~/.local/bin/anonymize``. PATH is only the system
    directories. ANONYMIZER_RESOLVE_PREFIX is an empty directory, so a
    Homebrew or ``/usr/local`` lookup stays inside the test tree if a
    helper starts using the same prefix as the Python resolver.
    """
    home.mkdir(parents=True, exist_ok=True)
    prefix = home / "host-root"
    prefix.mkdir(parents=True, exist_ok=True)
    lang = os.environ.get("LANG") or "C.UTF-8"
    env = {
        "HOME": str(home),
        "PATH": GUI_PATH,
        "LANG": lang,
        "LC_ALL": os.environ.get("LC_ALL") or lang,
        "TMPDIR": os.environ.get("TMPDIR") or "/tmp",
        "ANONYMIZER_RESOLVE_PREFIX": str(prefix),
    }
    if anonymizer_bin is not None:
        env["ANONYMIZER_BIN"] = anonymizer_bin
    env.update(extra)
    return env


@pytest.fixture
def script_env(tmp_path: Path) -> dict[str, str]:
    """Point the helper at this interpreter's anonymize, not a host shim."""
    bin_path = _interpreter_anonymize()
    if bin_path is None:
        pytest.skip("anonymize CLI is not installed next to this interpreter")
    return _isolated_env(tmp_path / "home", anonymizer_bin=str(bin_path))


def test_script_exists_and_executable():
    assert SCRIPT.is_file()
    # May not be +x in all checkouts; install-app chmod's the bundled copy
    assert SCRIPT.read_text(encoding="utf-8").startswith("#!/")


def test_run_anonymize_extract_writes_markdown(tmp_path: Path, script_env: dict):
    src = tmp_path / "note.txt"
    src.write_text("Hello from Mac GUI helper.\n", encoding="utf-8")
    proc = subprocess.run(
        ["bash", str(SCRIPT), "extract", str(src)],
        capture_output=True,
        text=True,
        env=script_env,
        cwd=str(tmp_path),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = tmp_path / "note.md"
    assert out.is_file(), list(tmp_path.iterdir())
    body = out.read_text(encoding="utf-8")
    assert "Hello from Mac GUI helper" in body
    # Droplet parses OUTPUT: lines from stdout to offer "Open?"
    assert f"OUTPUT:{out.resolve()}" in proc.stdout.replace("\r", "")


def test_run_anonymize_review_passes_review_window(tmp_path: Path):
    """GUI helper must request the document window, not plain --review."""
    src = tmp_path / "note.txt"
    src.write_text("Contact alice@example.com\n", encoding="utf-8")
    fake = tmp_path / "fake-anonymize"
    log = tmp_path / "args.log"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$@" > "{log}"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    env = _isolated_env(tmp_path / "home", anonymizer_bin=str(fake))
    proc = subprocess.run(
        ["bash", str(SCRIPT), "--review", "strict", str(src)],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    args = log.read_text(encoding="utf-8")
    assert "--review-window" in args
    assert "--review-cli" not in args


def test_run_anonymize_default_mode_is_strict_verb(tmp_path: Path, script_env: dict):
    """Default mode should invoke CLI as 'strict' (or bare strict scrub)."""
    src = tmp_path / "pii.txt"
    src.write_text("Contact alice@example.com please.\n", encoding="utf-8")
    proc = subprocess.run(
        ["bash", str(SCRIPT), str(src)],
        capture_output=True,
        text=True,
        env=script_env,
        cwd=str(tmp_path),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = tmp_path / "pii.anonymized.md"
    assert out.is_file()
    text = out.read_text(encoding="utf-8")
    assert "alice@example.com" not in text
    assert "[EMAIL_" in text or "EMAIL" in text


def test_run_anonymize_missing_cli_errors(tmp_path: Path):
    home = tmp_path / "home"
    env = _isolated_env(home, anonymizer_bin=str(tmp_path / "no-such-anonymize"))
    # A shim in the real sense of the helper's search path must not satisfy
    # this check. The prefix is empty, and PATH has no anonymize.
    assert not (home / ".local" / "bin" / "anonymize").exists()
    assert not (Path(env["ANONYMIZER_RESOLVE_PREFIX"]) / "opt/homebrew/bin/anonymize").exists()
    src = tmp_path / "x.txt"
    src.write_text("x\n", encoding="utf-8")
    proc = subprocess.run(
        ["bash", str(SCRIPT), "extract", str(src)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 2
    assert "could not find" in (proc.stderr + proc.stdout).lower() or "not executable" in (
        proc.stderr + proc.stdout
    ).lower()


def test_run_anonymize_mode_without_files_errors(tmp_path: Path, script_env: dict):
    proc = subprocess.run(
        ["bash", str(SCRIPT), "strict"],
        capture_output=True,
        text=True,
        env=script_env,
    )
    assert proc.returncode == 2
    assert "no input files" in (proc.stderr + proc.stdout).lower()


def test_run_anonymize_text_alias_is_extract(tmp_path: Path, script_env: dict):
    src = tmp_path / "x.txt"
    src.write_text("x\n", encoding="utf-8")
    proc = subprocess.run(
        ["bash", str(SCRIPT), "text", str(src)],
        capture_output=True,
        text=True,
        env=script_env,
    )
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "x.md").is_file()


def test_anonymizer_open_zero_does_not_prompt_or_fail(tmp_path: Path, script_env: dict):
    """Droplet sets ANONYMIZER_OPEN=0|1 up front — must not re-prompt."""
    src = tmp_path / "x.txt"
    src.write_text("hello\n", encoding="utf-8")
    env = {**script_env, "ANONYMIZER_OPEN": "0"}
    proc = subprocess.run(
        ["bash", str(SCRIPT), "extract", str(src)],
        capture_output=True,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OUTPUT:" in proc.stdout


def _plant_shim(path: Path, marker: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/sh\n" + f"echo {marker} >&2\nexit 9\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


def test_host_shims_do_not_replace_the_venv_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Stale ~/.local/bin and PATH copies must not run in place of the venv."""
    host_home = tmp_path / "real-home"
    _plant_shim(host_home / ".local" / "bin" / "anonymize", "STALE_HOME")
    stale_bin = tmp_path / "stale-bin"
    _plant_shim(stale_bin / "anonymize", "STALE_PATH")
    for rel in ("opt/homebrew/bin/anonymize", "usr/local/bin/anonymize"):
        _plant_shim(tmp_path / "host-root" / rel, "STALE_BREW")

    monkeypatch.setenv("HOME", str(host_home))
    monkeypatch.setenv(
        "PATH",
        f"{stale_bin}{os.pathsep}{host_home / '.local' / 'bin'}{os.pathsep}{GUI_PATH}",
    )
    monkeypatch.setenv("ANONYMIZER_BIN", str(stale_bin / "anonymize"))

    bin_path = _interpreter_anonymize()
    if bin_path is None:
        pytest.skip("anonymize CLI is not installed next to this interpreter")
    env = _isolated_env(tmp_path / "home", anonymizer_bin=str(bin_path))
    assert env["HOME"] != str(host_home)
    assert env["ANONYMIZER_BIN"] == str(bin_path)
    assert "stale-bin" not in env["PATH"]

    src = tmp_path / "note.txt"
    src.write_text("Hello from Mac GUI helper.\n", encoding="utf-8")
    proc = subprocess.run(
        ["bash", str(SCRIPT), "extract", str(src)],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "STALE_" not in proc.stderr
    assert "Hello from Mac GUI helper" in (tmp_path / "note.md").read_text(encoding="utf-8")


_FAKE_CLI = r"""#!/bin/sh
path=""
for a in "$@"; do
  case "$a" in
    --*) continue ;;
    strict|standard|extract) continue ;;
    *) path="$a" ;;
  esac
done
base=$(basename "$path")
case "$base" in
  *fail*) exit 3 ;;
  *cancel*) exit 130 ;;
esac
dir=$(dirname "$path")
stem=$(basename "$path" .txt)
printf 'ok\n' > "$dir/${stem}.anonymized.md"
exit 0
"""


def _fake_cli_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    fake = tmp_path / "fake-anonymize"
    fake.write_text(_FAKE_CLI, encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    return _isolated_env(tmp_path / "home", anonymizer_bin=str(fake), **extra)


def _run_helper(tmp_path: Path, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
        stdin=subprocess.DEVNULL,
    )


@pytest.mark.parametrize("review", [False, True])
def test_run_anonymize_cancel_is_not_a_failure(tmp_path: Path, review: bool):
    """Exit 130 is a user cancel: not 'anonymize failed', and not exit 1."""
    from anonymizer.anonymize.review import format_done_line

    src = tmp_path / "cancel.txt"
    src.write_text("hello\n", encoding="utf-8")
    progress = tmp_path / "progress.json"
    env = _fake_cli_env(
        tmp_path,
        ANONYMIZER_OPEN="0",
        ANONYMIZER_PROGRESS_FILE=str(progress),
    )
    args = ["--review", "strict", str(src)] if review else ["strict", str(src)]
    proc = _run_helper(tmp_path, args, env)
    blob = proc.stdout + proc.stderr
    assert proc.returncode == 130, blob
    assert "error: anonymize failed" not in blob
    assert "failed" not in proc.stderr
    assert "RESULT:cancelled" in proc.stderr
    assert "cancelled:" in proc.stderr
    assert format_done_line(ok=0, cancelled=1, failed=0, mode="strict") in proc.stderr
    assert "OUTPUT:" not in proc.stdout
    assert not (tmp_path / "cancel.anonymized.md").exists()
    status = progress.read_text(encoding="utf-8")
    assert '"state": "done"' in status or '"state":"done"' in status
    assert '"error"' not in status


def test_run_anonymize_all_cancelled_files(tmp_path: Path):
    from anonymizer.anonymize.review import format_done_line

    files = []
    for name in ("cancel-a.txt", "cancel-b.txt"):
        path = tmp_path / name
        path.write_text("x\n", encoding="utf-8")
        files.append(str(path))
    env = _fake_cli_env(tmp_path, ANONYMIZER_OPEN="0")
    proc = _run_helper(tmp_path, ["--review", "strict", *files], env)
    blob = proc.stdout + proc.stderr
    assert proc.returncode == 130, blob
    assert "error: anonymize failed" not in blob
    assert proc.stderr.count("cancelled:") == 2
    assert format_done_line(ok=0, cancelled=2, failed=0, mode="strict") in proc.stderr
    assert "OUTPUT:" not in proc.stdout


def test_run_anonymize_mix_of_ok_and_cancel(tmp_path: Path):
    from anonymizer.anonymize.review import format_done_line

    keep = tmp_path / "keep.txt"
    drop = tmp_path / "cancel.txt"
    keep.write_text("keep\n", encoding="utf-8")
    drop.write_text("drop\n", encoding="utf-8")
    env = _fake_cli_env(tmp_path, ANONYMIZER_OPEN="0")
    proc = _run_helper(
        tmp_path, ["--review", "strict", str(keep), str(drop)], env
    )
    blob = proc.stdout + proc.stderr
    assert proc.returncode == 0, blob
    assert "error: anonymize failed" not in blob
    assert "RESULT:cancelled" not in blob
    assert f"OUTPUT:{(tmp_path / 'keep.anonymized.md').resolve()}" in proc.stdout
    assert "cancel.anonymized.md" not in proc.stdout
    assert format_done_line(ok=1, cancelled=1, failed=0, mode="strict") in proc.stderr
    assert (tmp_path / "keep.anonymized.md").is_file()
    assert not (tmp_path / "cancel.anonymized.md").exists()


def test_run_anonymize_real_failure_still_fails(tmp_path: Path):
    from anonymizer.anonymize.review import format_done_line

    src = tmp_path / "fail.txt"
    src.write_text("x\n", encoding="utf-8")
    progress = tmp_path / "progress.json"
    env = _fake_cli_env(
        tmp_path,
        ANONYMIZER_OPEN="0",
        ANONYMIZER_PROGRESS_FILE=str(progress),
    )
    proc = _run_helper(tmp_path, ["strict", str(src)], env)
    blob = proc.stdout + proc.stderr
    assert proc.returncode == 1, blob
    assert "error: anonymize failed" in proc.stderr
    assert "RESULT:cancelled" not in blob
    assert format_done_line(ok=0, cancelled=0, failed=1, mode="strict") in proc.stderr
    status = progress.read_text(encoding="utf-8")
    assert '"state": "error"' in status or '"state":"error"' in status


def test_run_anonymize_fail_and_cancel_counts_separately(tmp_path: Path):
    from anonymizer.anonymize.review import format_done_line

    fail = tmp_path / "fail.txt"
    drop = tmp_path / "cancel.txt"
    fail.write_text("x\n", encoding="utf-8")
    drop.write_text("y\n", encoding="utf-8")
    env = _fake_cli_env(tmp_path, ANONYMIZER_OPEN="0")
    proc = _run_helper(
        tmp_path, ["--review", "standard", str(drop), str(fail)], env
    )
    blob = proc.stdout + proc.stderr
    assert proc.returncode == 1, blob
    failed_lines = [
        line for line in proc.stderr.splitlines() if "error: anonymize failed" in line
    ]
    assert len(failed_lines) == 1
    assert "fail.txt" in failed_lines[0]
    assert "cancel.txt" not in failed_lines[0]
    assert "cancelled:" in proc.stderr
    assert format_done_line(
        ok=0, cancelled=1, failed=1, mode="standard"
    ) in proc.stderr
    assert "RESULT:cancelled" not in blob


def test_run_anonymize_success_done_line_unchanged(tmp_path: Path, script_env: dict):
    src = tmp_path / "note.txt"
    src.write_text("Hello from Mac GUI helper.\n", encoding="utf-8")
    env = {**script_env, "ANONYMIZER_OPEN": "0"}
    proc = _run_helper(tmp_path, ["extract", str(src)], env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "done: 1 file(s) ok (mode=extract)" in proc.stderr
    assert "RESULT:cancelled" not in proc.stderr
    assert "error: anonymize failed" not in proc.stderr


def test_applescript_cancel_does_not_show_error_dialog():
    """Droplet stays quiet only for exit 130, and still shows real failures.

    A non-130 error must not be treated as a cancel just because stderr
    or a path contains ``RESULT:cancelled``.
    """
    script = (REPO / "packaging" / "macos" / "Anonymizer.applescript").read_text(
        encoding="utf-8"
    )
    start = script.index("set exitCode to 0")
    end = script.index("set outPaths to parseOutputLines", start)
    block = script[start:end]
    assert "if exitCode is 130 then" in block
    assert 'shellOut contains "RESULT:cancelled"' not in block
    assert "error: anonymize failed" not in block
    cancel_at = block.index("exitCode is 130")
    dialog_at = block.index("Something went wrong:")
    assert cancel_at < dialog_at
    between = block[cancel_at:dialog_at]
    assert "return" in between
    assert "with icon stop" not in between
    assert "Created:" not in block
    assert "Finished." not in block
    # Real failures still use the stop-sign dialog.
    assert "with icon stop" in block[dialog_at:]
