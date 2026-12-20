"""Apply a discovered update. The availability check stays in update_check.

The Mac droplet and the Windows options window call this only after the user
presses Update. Failures return a status the banner can show. They do not
raise.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from anonymizer.util.update_check import is_allowed_setup_url, parse_sha256_digest

_BREW_PATH = "/opt/homebrew/bin:/usr/local/bin"
# GitHub release downloads redirect to one of these. Anything else is refused.
_DOWNLOAD_HOSTS = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
# 1.5 GB (1.5 GiB). Anonymizer-Setup-1.5.0.exe is 691,123,489 bytes.
MAX_SETUP_BYTES = 1536 * 1024 * 1024
_READ_CHUNK = 64 * 1024
# Inno Setup: 2 = user cancelled before files were copied, 5 = cancelled
# during copy (setup rolls back by default). Other non-zero codes are failures.
_INNO_CANCELLED = frozenset({2, 5})


@dataclass(frozen=True)
class ApplyStatus:
    status: str
    detail: str = ""
    html_url: str = ""
    version: str = ""

    def to_json(self) -> str:
        return json.dumps(
            {
                "status": self.status,
                "detail": self.detail,
                "html_url": self.html_url,
                "version": self.version,
            }
        )


def mac_manual_steps() -> str:
    return (
        "Update failed. Quit Anonymizer. In Terminal run: "
        "brew uninstall --cask anonymizer-app && brew uninstall anonymizer "
        "&& brew install --cask anonymizer-app. "
        "If this copy did not come from Homebrew, move Anonymizer.app out of "
        "Applications and install the new zip from the release."
    )


def windows_manual_steps(version: str) -> str:
    return (
        "Update failed. Quit Anonymizer, uninstall it in Settings → Apps, "
        f"then download and run Anonymizer-Setup-{version}.exe from the release."
    )


def _brew_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PATH"] = _BREW_PATH + os.pathsep + env.get("PATH", "")
    return env


def _brew_bin() -> str | None:
    for candidate in ("/opt/homebrew/bin/brew", "/usr/local/bin/brew"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def homebrew_cask_installed() -> bool:
    brew = _brew_bin()
    if brew is None:
        return False
    try:
        proc = subprocess.run(
            [brew, "list", "--cask", "anonymizer-app"],
            capture_output=True,
            text=True,
            env=_brew_env(),
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def mac_can_update(app_path: str) -> bool:
    """True when this running app is the Homebrew cask in /Applications."""
    path = os.path.normpath(app_path)
    if path != "/Applications/Anonymizer.app":
        return False
    return homebrew_cask_installed()


def apply_mac_update(app_path: str, *, html_url: str, version: str) -> ApplyStatus:
    if not mac_can_update(app_path):
        return ApplyStatus("open-release", html_url=html_url, version=version)
    brew = _brew_bin()
    if brew is None:
        return ApplyStatus(
            "fail",
            detail=mac_manual_steps(),
            html_url=html_url,
            version=version,
        )
    try:
        proc = subprocess.run(
            [brew, "upgrade", "anonymizer", "anonymizer-app"],
            capture_output=True,
            text=True,
            env=_brew_env(),
            timeout=3600,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ApplyStatus(
            "fail",
            detail=mac_manual_steps(),
            html_url=html_url,
            version=version,
        )
    if proc.returncode != 0:
        return ApplyStatus(
            "fail",
            detail=mac_manual_steps(),
            html_url=html_url,
            version=version,
        )
    return ApplyStatus("ok", html_url=html_url, version=version)


def is_allowed_download_hop(url: str) -> bool:
    """True for https on a GitHub release host, with no userinfo.

    Used for the setup URL, every redirect, and the final response URL.
    """
    if not isinstance(url, str) or not url:
        return False
    if any(ch.isspace() for ch in url) or "\\" in url:
        return False
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.hostname not in _DOWNLOAD_HOSTS:
        return False
    if parsed.port not in (None, 443):
        return False
    return True


class _AllowlistedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse a redirect that leaves the GitHub release hosts.

    urllib follows redirects before the body is visible. Each hop is checked
    here. ``download_setup`` also checks the URL it was given and the final
    ``geturl()``.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        current = getattr(req, "full_url", "") or ""
        absolute = urllib.parse.urljoin(current, newurl)
        if not is_allowed_download_hop(absolute):
            parsed = urllib.parse.urlsplit(absolute)
            raise urllib.error.URLError(
                f"redirect host not allowed: {parsed.scheme}://{parsed.hostname}"
            )
        return super().redirect_request(req, fp, code, msg, headers, absolute)


def _remove_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return


def _content_length_allowed(headers: object) -> bool:
    """False when Content-Length is present and unusable or over the cap.

    A missing length is allowed; the read loop still stops past 1.5 GB.
    """
    if headers is None:
        return True
    getter = getattr(headers, "get", None)
    if not callable(getter):
        return False
    raw = getter("Content-Length")
    if raw is None:
        raw = getter("content-length")
    if raw is None:
        return True
    if isinstance(raw, int):
        declared = raw
    else:
        text = str(raw).strip()
        if not text.isdecimal():
            return False
        try:
            declared = int(text)
        except ValueError:
            return False
    return 0 <= declared <= MAX_SETUP_BYTES


def download_setup(
    url: str,
    version: str,
    dest: Path,
    *,
    setup_sha256: str | None,
) -> bool:
    """Stream ``url`` to ``dest`` and require the release asset's SHA-256.

    Returns False and deletes ``dest`` when the digest is missing or wrong,
    a hop leaves the allowlist, or the body exceeds 1.5 GB. Never raises.
    """
    expected = parse_sha256_digest(setup_sha256, allow_bare=True)
    if (
        expected is None
        or not is_allowed_setup_url(url, version)
        or not is_allowed_download_hop(url)
    ):
        _remove_file(dest)
        return False
    ok = False
    try:
        expected_raw = bytes.fromhex(expected)
        opener = urllib.request.build_opener(_AllowlistedRedirectHandler)
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "anonymizer-update-check"},
            method="GET",
        )
        with opener.open(req, timeout=120) as resp:  # noqa: S310
            final_url = resp.geturl()
            if not is_allowed_download_hop(final_url):
                return False
            if not _content_length_allowed(getattr(resp, "headers", None)):
                return False
            hasher = hashlib.sha256()
            total = 0
            with dest.open("wb") as handle:
                while True:
                    chunk = resp.read(_READ_CHUNK)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_SETUP_BYTES:
                        return False
                    hasher.update(chunk)
                    handle.write(chunk)
        if not hmac.compare_digest(hasher.digest(), expected_raw):
            return False
        if not dest.is_file() or dest.stat().st_size <= 0:
            return False
        ok = True
        return True
    except Exception:  # noqa: BLE001
        return False
    finally:
        if not ok:
            _remove_file(dest)


def apply_windows_update(
    *,
    setup_url: str,
    version: str,
    html_url: str,
    app_dir: str,
    setup_sha256: str | None = None,
) -> ApplyStatus:
    fail = ApplyStatus(
        "fail",
        detail=windows_manual_steps(version),
        html_url=html_url,
        version=version,
    )
    if not setup_url or not is_allowed_setup_url(setup_url, version):
        return fail
    if not is_allowed_download_hop(setup_url):
        return fail
    # Missing or malformed digest refuses before any download or temp file.
    if parse_sha256_digest(setup_sha256, allow_bare=True) is None:
        return fail
    fd, name = tempfile.mkstemp(prefix="Anonymizer-Setup-", suffix=".exe")
    os.close(fd)
    dest = Path(name)
    try:
        if not download_setup(
            setup_url,
            version,
            dest,
            setup_sha256=setup_sha256,
        ):
            return fail
        # Visible wizard: no /VERYSILENT and no /SUPPRESSMSGBOXES, so the
        # user can see the installer and SmartScreen. /NORESTART avoids a
        # reboot; /DIR keeps this install's folder.
        # The finish page starts Anonymizer once if its checkbox stays
        # checked (the default). Do not start a second copy here. A cancel
        # or any other failure never reaches that checkbox. Clearing the
        # checkbox means the user does not want the app opened; this
        # process may already have been closed so Setup can replace files
        # (CloseApplications=force, RestartApplications=no), so there is no
        # reliable way to start it from here in that case.
        proc = subprocess.run(
            [
                str(dest),
                "/NORESTART",
                f"/DIR={app_dir}",
            ],
            check=False,
        )
        if proc.returncode in _INNO_CANCELLED:
            # Do not start the new exe, and do not tell the user to uninstall.
            # The GUI closes the old window only after status "ok".
            return ApplyStatus(
                "cancelled",
                detail="Update cancelled. The new version was not started.",
                html_url=html_url,
                version=version,
            )
        if proc.returncode != 0:
            return fail
    except (OSError, subprocess.TimeoutExpired):
        return fail
    finally:
        # The installer has exited (or never started). Drop the temp exe.
        _remove_file(dest)
    return ApplyStatus("ok", html_url=html_url, version=version)


def main(argv: list[str] | None = None) -> int:
    """Mac droplet entry: ``python -m anonymizer.util.update_apply mac APP``.

    Always exits 0. One JSON object on stdout.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2 or args[0] != "mac":
        sys.stdout.write(ApplyStatus("fail", detail=mac_manual_steps()).to_json() + "\n")
        return 0
    app_path = args[1]
    # The release URL and version are optional trailing args from the banner.
    html_url = args[2] if len(args) > 2 else ""
    version = args[3] if len(args) > 3 else ""
    result = apply_mac_update(app_path, html_url=html_url, version=version)
    sys.stdout.write(result.to_json() + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
