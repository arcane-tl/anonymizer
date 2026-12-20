"""Update apply decisions. No network and no Homebrew."""

from __future__ import annotations

import hashlib
import subprocess
import tempfile
import urllib.error
import urllib.request
from email.message import EmailMessage
from pathlib import Path

import pytest

from anonymizer.util.update_apply import (
    MAX_SETUP_BYTES,
    _AllowlistedRedirectHandler,
    apply_windows_update,
    is_allowed_download_hop,
    mac_can_update,
    mac_manual_steps,
    windows_manual_steps,
)


def test_mac_can_update_requires_applications_path(monkeypatch) -> None:
    monkeypatch.setattr(
        "anonymizer.util.update_apply.homebrew_cask_installed",
        lambda: True,
    )
    assert mac_can_update("/Applications/Anonymizer.app") is True
    assert mac_can_update("/Users/ttl/Applications/Anonymizer.app") is False


def test_manual_steps_name_the_release() -> None:
    assert "brew uninstall --cask anonymizer-app" in mac_manual_steps()
    assert "Anonymizer-Setup-1.6.0.exe" in windows_manual_steps("1.6.0")
    assert "Settings" in windows_manual_steps("1.6.0")


_VERSION = "9.9.9"
_SETUP_URL = (
    "https://github.com/arcane-tl/anonymizer/releases/download/"
    f"v{_VERSION}/Anonymizer-Setup-{_VERSION}.exe"
)
_HTML = "https://github.com/arcane-tl/anonymizer/releases/tag/v9.9.9"
_BODY = b"MZ-anonymizer-setup-bytes"
_DIGEST = hashlib.sha256(_BODY).hexdigest()
_OBJECTS = (
    "https://objects.githubusercontent.com/github-production-release-asset/1/setup.exe?jwt=1"
)
_RELEASE_ASSETS = (
    "https://release-assets.githubusercontent.com/github-production-release-asset/1/setup.exe"
)


class _Response:
    def __init__(
        self,
        body: bytes,
        final_url: str,
        headers: dict[str, str] | None,
    ) -> None:
        self._body = body
        self._final_url = final_url
        self.headers = headers
        self.reads = 0

    def geturl(self) -> str:
        return self._final_url

    def read(self, n: int = -1) -> bytes:
        self.reads += 1
        if n is None or n < 0:
            n = len(self._body)
        if not self._body:
            return b""
        take = self._body[:n]
        self._body = self._body[n:]
        return take

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


class _Launch:
    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.run_args: list[list[str]] = []
        self.popen_args: list[list[str]] = []
        self.saw_file = False

    def run(self, args: list[str], check: bool = False) -> subprocess.CompletedProcess[str]:
        del check
        self.run_args.append(list(args))
        path = Path(args[0])
        self.saw_file = path.is_file() and path.stat().st_size > 0
        return subprocess.CompletedProcess(args, self.returncode)

    def popen(self, args: list[str], close_fds: bool = False) -> object:
        del close_fds
        self.popen_args.append(list(args))
        return object()


def _redirect_handlers(handlers: tuple[object, ...]) -> list[urllib.request.HTTPRedirectHandler]:
    found: list[urllib.request.HTTPRedirectHandler] = []
    for handler in handlers:
        if isinstance(handler, type) and issubclass(handler, urllib.request.HTTPRedirectHandler):
            found.append(handler())
        elif isinstance(handler, urllib.request.HTTPRedirectHandler):
            found.append(handler)
    if not found:
        raise AssertionError("download did not install a redirect handler")
    return found


def _opener_returning(response: _Response) -> tuple[object, dict[str, bool]]:
    state = {"opened": False}

    def build(*handlers: object) -> object:
        class Opener:
            def open(self, req: object, timeout: float | None = None) -> _Response:
                del req, timeout
                state["opened"] = True
                _redirect_handlers(handlers)
                return response

        return Opener()

    return build, state


def _opener_redirecting(target: str, response: _Response) -> tuple[object, dict[str, bool]]:
    """Call the production redirect handler, then serve *response* if it allows the hop."""
    state = {"opened": False}

    def build(*handlers: object) -> object:
        class Opener:
            def open(self, req: object, timeout: float | None = None) -> _Response:
                del timeout
                state["opened"] = True
                for handler in _redirect_handlers(handlers):
                    handler.redirect_request(
                        req,
                        None,
                        302,
                        "Found",
                        EmailMessage(),
                        target,
                    )
                return response

        return Opener()

    return build, state


def _matching_response(final_url: str, headers: dict[str, str] | None = None) -> _Response:
    return _Response(
        _BODY,
        final_url,
        {"Content-Length": str(len(_BODY))} if headers is None else headers,
    )


def _run_apply(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    digest: object,
    opener: object,
    launch: _Launch | None = None,
) -> tuple[object, _Launch]:
    real_mkstemp = tempfile.mkstemp

    def fake_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
        kwargs["dir"] = tmp_path
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr("anonymizer.util.update_apply.tempfile.mkstemp", fake_mkstemp)
    launch = launch or _Launch()
    monkeypatch.setattr("anonymizer.util.update_apply.subprocess.run", launch.run)
    monkeypatch.setattr("anonymizer.util.update_apply.subprocess.Popen", launch.popen)
    # A regression that uses urlopen directly would download a matching body
    # and launch the installer, which the caller asserts did not happen.
    monkeypatch.setattr(
        "anonymizer.util.update_apply.urllib.request.urlopen",
        lambda *_args, **_kwargs: _matching_response(_SETUP_URL),
    )
    monkeypatch.setattr("anonymizer.util.update_apply.urllib.request.build_opener", opener)
    result = apply_windows_update(
        setup_url=_SETUP_URL,
        version=_VERSION,
        html_url=_HTML,
        app_dir=str(tmp_path / "app"),
        setup_sha256=digest,  # type: ignore[arg-type]
    )
    return result, launch


def test_setup_cap_is_one_and_a_half_gib() -> None:
    assert MAX_SETUP_BYTES == 1536 * 1024 * 1024
    # The old 300 MiB cap is below the published 1.5.0 setup.
    assert 300 * 1024 * 1024 < 691_123_489 < MAX_SETUP_BYTES


def _iss_text() -> str:
    path = (
        Path(__file__).resolve().parents[1]
        / "packaging"
        / "windows"
        / "installer"
        / "anonymizer.iss"
    )
    return path.read_text(encoding="utf-8")


def _run_section(iss: str) -> str:
    after = iss.split("[Run]", 1)[1]
    return after.split("\n[", 1)[0]


def _finish_page_launches_by_default(cmd: list[str]) -> bool:
    """True when Setup's own finish page will start Anonymizer once.

    The shipped [Run] entry is postinstall and checked by default. skipifsilent
    skips it only for /SILENT and /VERYSILENT, which the updater does not pass.
    """
    if "/SILENT" in cmd or "/VERYSILENT" in cmd:
        return False
    run = _run_section(_iss_text())
    launches = [
        line
        for line in run.splitlines()
        if "MyAppExeName" in line and "postinstall" in line and "unchecked" not in line
    ]
    return len(launches) == 1


def _assert_visible_setup_cmd(cmd: list[str], app_dir: Path) -> None:
    assert cmd[0].endswith(".exe")
    assert "/NORESTART" in cmd
    assert f"/DIR={app_dir}" in cmd
    assert "/VERYSILENT" not in cmd
    assert "/SUPPRESSMSGBOXES" not in cmd
    assert "/SILENT" not in cmd
    # Leave Setup's close behaviour alone. /NOCLOSEAPPLICATIONS would skip
    # closing a running Anonymizer.exe; /NOFORCECLOSEAPPLICATIONS would
    # drop the force shutdown the .iss asks for.
    assert "/NOCLOSEAPPLICATIONS" not in cmd
    assert "/NOFORCECLOSEAPPLICATIONS" not in cmd


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        (_SETUP_URL, True),
        (_OBJECTS, True),
        (_RELEASE_ASSETS, True),
        ("https://github.com:443/anonymizer.exe", True),
        ("https://GitHub.com/arcane-tl/anonymizer/releases/latest", True),
        ("http://github.com/arcane-tl/anonymizer/releases/download/v9.9.9/x.exe", False),
        ("http://objects.githubusercontent.com/a", False),
        ("https://evil.example.com/setup.exe", False),
        ("https://github.com.evil.com/setup.exe", False),
        ("https://objects.githubusercontent.com.evil.com/a", False),
        ("https://release-assets.githubusercontent.com.evil.com/a", False),
        ("https://user@github.com/a", False),
        ("https://user:secret@objects.githubusercontent.com/a", False),
        ("https://github.com:8443/a", False),
        ("https://sub.github.com/a", False),
        ("https://github.com%2eevil.com/a", False),
        ("ftp://github.com/a", False),
        ("", False),
    ],
)
def test_download_hop_allowlist(url: str, allowed: bool) -> None:
    assert is_allowed_download_hop(url) is allowed


def test_dedicated_opener_blocks_bad_redirects() -> None:
    opener = urllib.request.build_opener(_AllowlistedRedirectHandler)
    kinds = [type(handler) for handler in opener.handlers]
    assert kinds.count(_AllowlistedRedirectHandler) == 1
    assert urllib.request.HTTPRedirectHandler not in kinds
    handler = next(
        handler
        for handler in opener.handlers
        if type(handler) is _AllowlistedRedirectHandler
    )
    req = urllib.request.Request(_SETUP_URL)
    for bad in (
        "https://evil.example.com/setup.exe",
        "http://github.com/arcane-tl/anonymizer/releases/download/v9.9.9/x.exe",
        "https://user@github.com/setup.exe",
        "//evil.example.com/setup.exe",
    ):
        with pytest.raises(urllib.error.URLError):
            handler.redirect_request(req, None, 302, "Found", EmailMessage(), bad)
    allowed = handler.redirect_request(
        req,
        None,
        302,
        "Found",
        EmailMessage(),
        _RELEASE_ASSETS,
    )
    assert allowed is not None
    assert allowed.full_url.startswith("https://release-assets.githubusercontent.com/")


def test_digest_mismatch_does_not_run_installer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    opener, state = _opener_returning(_matching_response(_OBJECTS))
    result, launch = _run_apply(
        monkeypatch,
        tmp_path,
        digest="ab" * 32,
        opener=opener,
    )
    assert result.status == "fail"
    assert state["opened"] is True
    assert launch.run_args == []
    assert launch.popen_args == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "digest",
    [
        None,
        "",
        "md5:" + ("ab" * 32),
        "sha1:" + ("ab" * 20),
        "sha256:" + ("ab" * 31),
        "sha256:" + ("ab" * 32) + "aa",
        "sha256:" + ("gg" * 32),
        "sha256:" + _DIGEST + "\n",
        "gg" * 32,
        "ab" * 31,
    ],
)
def test_missing_or_malformed_digest_does_not_run_installer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, digest: object
) -> None:
    opener, state = _opener_returning(_matching_response(_SETUP_URL))
    result, launch = _run_apply(monkeypatch, tmp_path, digest=digest, opener=opener)
    assert result.status == "fail"
    assert state["opened"] is False
    assert launch.run_args == []
    assert launch.popen_args == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "redirect_to",
    [
        "https://evil.example.com/Anonymizer-Setup-9.9.9.exe",
        (
            "http://github.com/arcane-tl/anonymizer/releases/download/"
            "v9.9.9/Anonymizer-Setup-9.9.9.exe"
        ),
    ],
)
def test_bad_redirect_does_not_run_installer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, redirect_to: str
) -> None:
    # If the hop were allowed, this response would verify and launch.
    opener, state = _opener_redirecting(redirect_to, _matching_response(_SETUP_URL))
    result, launch = _run_apply(monkeypatch, tmp_path, digest=_DIGEST, opener=opener)
    assert result.status == "fail"
    assert state["opened"] is True
    assert launch.run_args == []
    assert launch.popen_args == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "final_url",
    [
        "https://evil.example.com/setup.exe",
        "http://objects.githubusercontent.com/setup.exe",
        "http://github.com/setup.exe",
    ],
)
def test_bad_final_url_does_not_run_installer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, final_url: str
) -> None:
    opener, state = _opener_returning(_matching_response(final_url))
    result, launch = _run_apply(monkeypatch, tmp_path, digest=_DIGEST, opener=opener)
    assert result.status == "fail"
    assert state["opened"] is True
    assert launch.run_args == []
    assert launch.popen_args == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "content_length",
    [
        str(MAX_SETUP_BYTES + 1),
        str(MAX_SETUP_BYTES + (1024 * 1024)),
        "nope",
        "-1",
    ],
)
def test_content_length_over_cap_does_not_run_installer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content_length: str
) -> None:
    response = _matching_response(
        _SETUP_URL,
        headers={"Content-Length": content_length},
    )
    opener, state = _opener_returning(response)
    result, launch = _run_apply(monkeypatch, tmp_path, digest=_DIGEST, opener=opener)
    assert result.status == "fail"
    assert state["opened"] is True
    assert response.reads == 0
    assert launch.run_args == []
    assert launch.popen_args == []
    assert list(tmp_path.iterdir()) == []


def test_stream_over_cap_does_not_run_installer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Declared length is under the cap. The body is one small chunk object
    # yielded several times, past a patched cap, so this does not allocate
    # 1.5 GB. Without the cap the full body would match and the installer
    # would run.
    chunk = b"abcdefgh"
    repeats = 5
    cap = len(chunk) * 3
    full = chunk * repeats
    monkeypatch.setattr("anonymizer.util.update_apply.MAX_SETUP_BYTES", cap)
    monkeypatch.setattr("anonymizer.util.update_apply._READ_CHUNK", len(chunk))

    class _Repeat(_Response):
        def __init__(self) -> None:
            super().__init__(
                b"",
                _SETUP_URL,
                {"Content-Length": str(len(chunk))},
            )
            self._left = repeats
            self._chunk_ref = chunk

        def read(self, n: int = -1) -> bytes:
            del n
            self.reads += 1
            if self._left <= 0:
                return b""
            self._left -= 1
            return self._chunk_ref

    response = _Repeat()
    opener, state = _opener_returning(response)
    result, launch = _run_apply(
        monkeypatch,
        tmp_path,
        digest=hashlib.sha256(full).hexdigest(),
        opener=opener,
    )
    assert result.status == "fail"
    assert state["opened"] is True
    assert response.reads == 4
    assert response._chunk_ref is chunk
    assert launch.run_args == []
    assert launch.popen_args == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("final_url", [_OBJECTS, _RELEASE_ASSETS])
@pytest.mark.parametrize("digest", [_DIGEST, "SHA256:" + _DIGEST.upper()])
def test_matching_digest_runs_visible_installer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    final_url: str,
    digest: str,
) -> None:
    monkeypatch.setattr("anonymizer.util.update_apply._READ_CHUNK", 4)
    response = _matching_response(final_url)
    opener, state = _opener_redirecting(final_url, response)
    app_dir = tmp_path / "app"
    result, launch = _run_apply(monkeypatch, tmp_path, digest=digest, opener=opener)
    assert result.status == "ok"
    assert state["opened"] is True
    assert response.reads > 1
    assert launch.saw_file is True
    assert len(launch.run_args) == 1
    cmd = launch.run_args[0]
    _assert_visible_setup_cmd(cmd, app_dir)
    # Setup's finish-page checkbox starts the app once. The updater must not.
    assert launch.popen_args == []
    assert int(_finish_page_launches_by_default(cmd)) + len(launch.popen_args) == 1
    assert list(tmp_path.iterdir()) == []


def test_content_length_at_cap_still_downloads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    response = _matching_response(
        _SETUP_URL,
        headers={"Content-Length": str(MAX_SETUP_BYTES)},
    )
    opener, _state = _opener_returning(response)
    result, launch = _run_apply(monkeypatch, tmp_path, digest=_DIGEST, opener=opener)
    assert result.status == "ok"
    assert response.reads > 0
    assert len(launch.run_args) == 1
    _assert_visible_setup_cmd(launch.run_args[0], tmp_path / "app")
    assert launch.popen_args == []


def test_content_length_of_published_setup_is_accepted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Anonymizer-Setup-1.5.0.exe. Header only; the body stays the tiny fixture.
    published = 691_123_489
    assert published <= MAX_SETUP_BYTES
    response = _matching_response(
        _SETUP_URL,
        headers={"Content-Length": str(published)},
    )
    opener, _state = _opener_returning(response)
    result, launch = _run_apply(monkeypatch, tmp_path, digest=_DIGEST, opener=opener)
    assert result.status == "ok"
    assert response.reads > 0
    assert len(launch.run_args) == 1
    _assert_visible_setup_cmd(launch.run_args[0], tmp_path / "app")
    assert launch.popen_args == []


@pytest.mark.parametrize("returncode", [2, 5])
def test_installer_cancel_does_not_start_new_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, returncode: int
) -> None:
    opener, _state = _opener_returning(_matching_response(_SETUP_URL))
    result, launch = _run_apply(
        monkeypatch,
        tmp_path,
        digest=_DIGEST,
        opener=opener,
        launch=_Launch(returncode=returncode),
    )
    assert result.status == "cancelled"
    assert "not started" in result.detail
    assert len(launch.run_args) == 1
    _assert_visible_setup_cmd(launch.run_args[0], tmp_path / "app")
    # Exit 2 and 5 never reach the finish-page launch. The updater must not
    # start the app either.
    assert launch.popen_args == []
    assert launch.saw_file is True
    assert list(tmp_path.iterdir()) == []


def test_installer_failure_does_not_start_new_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    opener, _state = _opener_returning(_matching_response(_SETUP_URL))
    result, launch = _run_apply(
        monkeypatch,
        tmp_path,
        digest=_DIGEST,
        opener=opener,
        launch=_Launch(returncode=1),
    )
    assert result.status == "fail"
    assert "Anonymizer-Setup-9.9.9.exe" in result.detail
    assert len(launch.run_args) == 1
    _assert_visible_setup_cmd(launch.run_args[0], tmp_path / "app")
    assert launch.popen_args == []
    assert list(tmp_path.iterdir()) == []


def test_windows_options_window_passes_digest() -> None:
    source = (
        Path(__file__).resolve().parents[1] / "src" / "anonymizer" / "gui" / "app.py"
    ).read_text(encoding="utf-8")
    assert "setup_sha256=notice.setup_sha256" in source
