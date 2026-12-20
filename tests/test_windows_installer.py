"""Structure of the Windows Inno Setup script.

An upgrade must drop the previous payload under {app} before the new
files are copied, and it must close a running Anonymizer.exe so those
files are not locked. User settings live outside {app}.
"""

from __future__ import annotations

from pathlib import Path

ISS = (
    Path(__file__).resolve().parents[1]
    / "packaging"
    / "windows"
    / "installer"
    / "anonymizer.iss"
)

# filesandordirs deletes a directory tree or a single file. VERSION is a file.
PAYLOAD = (
    r"{app}\runtime",
    r"{app}\app",
    r"{app}\bin",
    r"{app}\VERSION",
)

# InstallDelete must not name config, state, or cache. {app} is the install
# dir only; these markers are how a user-data path would show up in the script.
_USER_DATA = (
    "userprofile",
    ".config",
    ".cache",
    ".local",
    "userdocs",
    "userappdata",
    "commonappdata",
    "localappdata",
)


def _sections(text: str) -> dict[str, str]:
    found: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if (
            stripped.startswith("[")
            and stripped.endswith("]")
            and ";" not in stripped
        ):
            current = stripped[1:-1]
            found.setdefault(current, [])
            continue
        if current is not None:
            found[current].append(line)
    return {name: "\n".join(lines) for name, lines in found.items()}


def _split_params(entry: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    quoted = False
    for ch in entry:
        if ch == '"':
            quoted = not quoted
            buf.append(ch)
        elif ch == ";" and not quoted:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf))
    return parts


def _entries(section: str) -> list[dict[str, str]]:
    """Parse section entries, joining Inno's trailing-backslash continuations."""
    logical: list[str] = []
    buf = ""
    for line in section.splitlines():
        raw = line.strip()
        if not raw or raw.startswith(";"):
            continue
        if raw.endswith("\\"):
            buf += raw[:-1].strip() + " "
            continue
        buf += raw
        logical.append(buf)
        buf = ""
    if buf.strip():
        logical.append(buf.strip())
    parsed: list[dict[str, str]] = []
    for entry in logical:
        params: dict[str, str] = {}
        for part in _split_params(entry):
            if ":" not in part:
                continue
            key, value = part.split(":", 1)
            params[key.strip().lower()] = value.strip().strip('"')
        if params:
            parsed.append(params)
    return parsed


def _directive(section: str, key: str) -> str | None:
    prefix = key.lower() + "="
    for line in section.splitlines():
        raw = line.strip()
        if not raw or raw.startswith(";"):
            continue
        if raw.lower().startswith(prefix):
            return raw.split("=", 1)[1].strip()
    return None


def test_install_delete_removes_previous_payload() -> None:
    sections = _sections(ISS.read_text(encoding="utf-8"))
    assert "InstallDelete" in sections
    entries = _entries(sections["InstallDelete"])
    names = [entry.get("name", "") for entry in entries]
    assert names == list(PAYLOAD)
    for entry in entries:
        assert entry.get("type", "").lower() == "filesandordirs"
        assert "*" not in entry["name"]
        assert entry["name"] != "{app}"
    # The new tree is still copied after the delete.
    files = sections["Files"]
    assert r"{#MyStageDir}\*" in files
    assert "recursesubdirs" in files


def test_install_delete_does_not_name_user_data() -> None:
    section = _sections(ISS.read_text(encoding="utf-8"))["InstallDelete"]
    active = "\n".join(
        line
        for line in section.splitlines()
        if line.strip() and not line.strip().startswith(";")
    ).lower()
    for marker in _USER_DATA:
        assert marker not in active
    names = [entry["name"].lower() for entry in _entries(section)]
    assert names == [name.lower() for name in PAYLOAD]


def test_setup_closes_running_anonymizer() -> None:
    text = ISS.read_text(encoding="utf-8")
    setup = _sections(text)["Setup"]
    # force: Restart Manager ends Anonymizer.exe if it ignores a normal
    # close. The GUI does not create a mutex, so AppMutex would not fire.
    assert _directive(setup, "CloseApplications") == "force"
    assert _directive(setup, "RestartApplications") == "no"
    assert _directive(setup, "AppMutex") is None
    active_setup = "\n".join(
        line
        for line in setup.splitlines()
        if line.strip() and not line.strip().startswith(";")
    )
    assert "AppMutex" not in active_setup
    # Visible setup can still launch from the finish page. /SILENT skips it.
    run = _entries(_sections(text)["Run"])
    launches = [
        entry
        for entry in run
        if "MyAppExeName" in entry.get("filename", "")
        and "postinstall" in entry.get("flags", "")
    ]
    assert len(launches) == 1
    assert "skipifsilent" in launches[0]["flags"]
    assert "unchecked" not in launches[0]["flags"]
