"""Windows Voikko candidates: order, failed-DLL fallback, and status text."""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path

import pytest

from anonymizer.anonymize import voikko_fi


class _DllCookie:
    def __init__(self, path: str, events: list[tuple[str, str]]) -> None:
        self.path = path
        self.events = events
        self.closed = False

    def close(self) -> None:
        self.closed = True
        self.events.append(("close", self.path))


def _clear_voikko_caches() -> None:
    voikko_fi.voikko_available.cache_clear()
    voikko_fi._voikko.cache_clear()
    voikko_fi._voikko_resolution.cache_clear()


@pytest.fixture(autouse=True)
def _reset_voikko_state():
    _clear_voikko_caches()
    yield
    voikko_fi._close_dll_directories()
    _clear_voikko_caches()


def _runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "executable", str(runtime / "python.exe"))
    return runtime


def _plant(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "libvoikko-1.dll").write_bytes(b"MZ")
    (folder / "5").mkdir()


def _winerror_193(filename: str) -> OSError:
    err = OSError(193, "%1 is not a valid Win32 application", filename)
    err.winerror = 193
    return err


def _install_fake(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fail: set[str],
    attempts: list[tuple[str | None, str | None]],
    events: list[tuple[str, str]],
    cookies: list[_DllCookie],
    exc_kind: str,
) -> types.ModuleType:
    module = types.ModuleType("libvoikko")

    class VoikkoException(Exception):
        pass

    class Voikko:
        _sharedLibrarySearchPath: str | None = "stale"
        _library: object = "stale"

        @classmethod
        def setLibrarySearchPath(cls, search_path: str | None) -> None:
            cls._sharedLibrarySearchPath = search_path

        def __init__(self, language: str, path: str | None = None) -> None:
            assert language == "fi"
            # A handle left by the previous candidate must already be gone.
            assert module._library is None
            assert Voikko._library is None
            search = Voikko._sharedLibrarySearchPath
            attempts.append((search, path))
            if search in fail:
                module._library = "poison"
                Voikko._library = "poison"
                if exc_kind == "voikko":
                    raise VoikkoException("Initialization of Voikko failed")
                raise _winerror_193(search or "")
            self.path = path

        def terminate(self) -> None:
            return None

        def analyze(self, word: str) -> list[dict[str, str]]:
            return [{"CLASS": "nimisana", "BASEFORM": word}]

    module.Voikko = Voikko
    module.VoikkoException = VoikkoException
    module._library = "stale"
    monkeypatch.setitem(sys.modules, "libvoikko", module)

    def add_dll_directory(path: str) -> _DllCookie:
        events.append(("add", path))
        cookie = _DllCookie(path, events)
        cookies.append(cookie)
        return cookie

    monkeypatch.setattr(os, "add_dll_directory", add_dll_directory, raising=False)
    return module


def test_windows_voikko_candidate_order(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    runtime = _runtime(monkeypatch, tmp_path)
    explicit = tmp_path / "from-env"
    local = tmp_path / "LocalAppData"
    monkeypatch.setenv("ANONYMIZER_VOIKKO_DIR", str(explicit))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    bundled = Path(sys.executable).resolve().parent / "voikko"
    assert bundled == runtime / "voikko"
    assert voikko_fi._windows_voikko_candidates() == [
        Path(explicit),
        bundled,
        Path(local) / "voikko",
    ]


def test_windows_voikko_candidates_without_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _runtime(monkeypatch, tmp_path)
    monkeypatch.delenv("ANONYMIZER_VOIKKO_DIR", raising=False)
    local = tmp_path / "LocalAppData"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    bundled = Path(sys.executable).resolve().parent / "voikko"
    assert voikko_fi._windows_voikko_candidates() == [bundled, Path(local) / "voikko"]


@pytest.mark.parametrize("exc_kind", ["oserror", "voikko"])
def test_failed_candidate_falls_through_without_poisoning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, exc_kind: str
):
    runtime = _runtime(monkeypatch, tmp_path)
    explicit = tmp_path / "from-env"
    bundled = runtime / "voikko"
    local = tmp_path / "LocalAppData" / "voikko"
    for folder in (explicit, bundled, local):
        _plant(folder)
    monkeypatch.setenv("ANONYMIZER_VOIKKO_DIR", str(explicit))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))

    attempts: list[tuple[str | None, str | None]] = []
    events: list[tuple[str, str]] = []
    cookies: list[_DllCookie] = []
    module = _install_fake(
        monkeypatch,
        fail={str(explicit)},
        attempts=attempts,
        events=events,
        cookies=cookies,
        exc_kind=exc_kind,
    )

    ok, detail = voikko_fi.voikko_available()
    check_ok, check_detail = voikko_fi.voikko_install_check()

    assert [item[0] for item in attempts] == [str(explicit), str(bundled), str(bundled)]
    assert attempts[0] == (str(explicit), str(explicit))
    assert attempts[1] == (str(bundled), str(bundled))
    assert str(local) not in {item[0] for item in attempts}
    assert ok is True
    assert check_ok is True
    assert str(bundled) in detail
    assert str(bundled) in check_detail
    assert "kissa" in check_detail
    assert str(explicit) not in detail
    assert str(explicit) not in check_detail
    assert module._library is None
    assert module.Voikko._library is None
    assert module.Voikko._sharedLibrarySearchPath == str(bundled)

    bad = [cookie for cookie in cookies if cookie.path == str(explicit)]
    good = [cookie for cookie in cookies if cookie.path == str(bundled)]
    assert bad and all(cookie.closed for cookie in bad)
    assert good and all(not cookie.closed for cookie in good)
    assert events.index(("close", str(explicit))) < events.index(("add", str(bundled)))


def test_bundled_winerror_falls_through_to_localappdata(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    runtime = _runtime(monkeypatch, tmp_path)
    bundled = runtime / "voikko"
    local = tmp_path / "LocalAppData" / "voikko"
    _plant(bundled)
    _plant(local)
    monkeypatch.delenv("ANONYMIZER_VOIKKO_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))

    attempts: list[tuple[str | None, str | None]] = []
    events: list[tuple[str, str]] = []
    cookies: list[_DllCookie] = []
    _install_fake(
        monkeypatch,
        fail={str(bundled)},
        attempts=attempts,
        events=events,
        cookies=cookies,
        exc_kind="oserror",
    )

    ok, detail = voikko_fi.voikko_available()
    check_ok, check_detail = voikko_fi.voikko_install_check()

    assert [item[0] for item in attempts] == [str(bundled), str(local), str(local)]
    assert ok is True and check_ok is True
    assert str(local) in detail
    assert str(local) in check_detail
    assert "kissa" in check_detail
    assert str(bundled) not in detail
    assert events.index(("close", str(bundled))) < events.index(("add", str(local)))


def test_all_windows_candidates_fail_reports_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    runtime = _runtime(monkeypatch, tmp_path)
    explicit = tmp_path / "from-env"
    bundled = runtime / "voikko"
    local = tmp_path / "LocalAppData" / "voikko"
    for folder in (explicit, bundled, local):
        _plant(folder)
    monkeypatch.setenv("ANONYMIZER_VOIKKO_DIR", str(explicit))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))

    attempts: list[tuple[str | None, str | None]] = []
    events: list[tuple[str, str]] = []
    cookies: list[_DllCookie] = []
    module = _install_fake(
        monkeypatch,
        fail={str(explicit), str(bundled), str(local)},
        attempts=attempts,
        events=events,
        cookies=cookies,
        exc_kind="oserror",
    )

    ok, detail = voikko_fi.voikko_available()
    check_ok, check_detail = voikko_fi.voikko_install_check()

    assert [item[0] for item in attempts] == [str(explicit), str(bundled), str(local)]
    assert ok is False and check_ok is False
    assert detail == check_detail
    assert "unavailable" in detail
    assert "not a valid Win32 application" in detail
    assert module.Voikko._sharedLibrarySearchPath is None
    assert module._library is None
    assert module.Voikko._library is None
    assert cookies and all(cookie.closed for cookie in cookies)
