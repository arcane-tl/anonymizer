"""Builtin template packs must ship inside the frozen Windows GUI.

The options window loads packs from the directory next to
``anonymizer.anonymize.templates``. PyInstaller stores that module under
the bundle root, so the YAML files have to be datas at
``anonymizer/templates/builtin``. The runtime wheel copy is a different tree.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

from anonymizer.anonymize import templates as templates_mod

REPO = Path(__file__).resolve().parents[1]
SPEC = REPO / "packaging" / "windows" / "Anonymizer.spec"
SRC_BUILTIN = REPO / "src" / "anonymizer" / "templates" / "builtin"
BUILTIN_FILES = (
    "en-field-labels.yaml",
    "en-legal-boilerplate.yaml",
    "fi-field-labels.yaml",
    "fi-legal-boilerplate.yaml",
)
BUILTIN_IDS = tuple(name.removesuffix(".yaml") for name in BUILTIN_FILES)


def _load_spec() -> tuple[dict, list[tuple[str, str]]]:
    """Execute the spec with stubbed PyInstaller entry points."""
    captured: dict[str, list] = {}

    class _Analysis:
        def __init__(self, *args, **kwargs):
            datas = kwargs.get("datas")
            if datas is None and len(args) >= 4:
                datas = args[3]
            captured["datas"] = list(datas or [])
            self.pure = []
            self.zipped_data = None
            self.scripts = []
            self.binaries = list(kwargs.get("binaries") or [])
            self.zipfiles = []
            self.datas = captured["datas"]

    def _unused(*_args, **_kwargs):
        return None

    namespace = {
        "__file__": str(SPEC),
        "__name__": "Anonymizer_spec",
        "SPECPATH": str(SPEC.parent),
        "Analysis": _Analysis,
        "PYZ": _unused,
        "EXE": _unused,
        "COLLECT": _unused,
    }
    code = SPEC.read_text(encoding="utf-8")
    exec(compile(code, str(SPEC), "exec"), namespace)
    return namespace, captured["datas"]


@pytest.fixture(scope="module")
def loaded_spec() -> tuple[dict, list[tuple[str, str]]]:
    return _load_spec()


def _assert_four(packs) -> None:
    by_id = {pack.id: pack for pack in packs}
    assert set(by_id) == set(BUILTIN_IDS)
    for tid in BUILTIN_IDS:
        pack = by_id[tid]
        assert pack.builtin is True
        assert pack.default is True
        assert pack.path is not None
        assert pack.path.name == f"{tid}.yaml"
    assert "VAT" in by_id["en-field-labels"].allow
    assert "Force Majeure" in by_id["en-legal-boilerplate"].allow
    assert "Y-tunnus" in by_id["fi-field-labels"].allow
    assert "Sopimusosapuoli" in by_id["fi-legal-boilerplate"].allow


def _copy_builtins(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for name in BUILTIN_FILES:
        shutil.copyfile(SRC_BUILTIN / name, dest / name)


def _point_at_layout(
    monkeypatch: pytest.MonkeyPatch,
    module_file: Path,
    *,
    frozen_root: Path | None,
) -> None:
    module_file.parent.mkdir(parents=True, exist_ok=True)
    if not module_file.is_file():
        module_file.write_text("# layout stand-in\n", encoding="utf-8")
    monkeypatch.setattr(templates_mod, "__file__", str(module_file))
    if frozen_root is None:
        monkeypatch.delattr(sys, "frozen", raising=False)
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    else:
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(frozen_root), raising=False)


def test_spec_bundles_builtin_templates_at_loader_path(loaded_spec) -> None:
    namespace, datas = loaded_spec
    source, dest = namespace["builtin_templates_datas"](REPO)
    # Same relative walk as builtin_templates_dir(), from the frozen module.
    frozen_module = Path("anonymizer") / "anonymize" / "templates.py"
    expected = (frozen_module.parent.parent / "templates" / "builtin").as_posix()
    assert expected == "anonymizer/templates/builtin"
    assert dest == expected
    assert Path(source).resolve() == SRC_BUILTIN.resolve()
    for name in BUILTIN_FILES:
        assert (Path(source) / name).is_file()
    assert (source, dest) in datas


def test_builtin_templates_datas_missing_directory(loaded_spec, tmp_path: Path) -> None:
    fn = loaded_spec[0]["builtin_templates_datas"]
    with pytest.raises(SystemExit, match="builtin templates directory missing"):
        fn(tmp_path)


def test_builtin_templates_datas_missing_file(loaded_spec, tmp_path: Path) -> None:
    fn = loaded_spec[0]["builtin_templates_datas"]
    builtin = tmp_path / "src" / "anonymizer" / "templates" / "builtin"
    builtin.mkdir(parents=True)
    for name in BUILTIN_FILES[:-1]:
        (builtin / name).write_text("id: placeholder\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="fi-legal-boilerplate.yaml"):
        fn(tmp_path)


def test_source_tree_discovers_four_builtin_packs(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ANONYMIZER_TEMPLATES", str(tmp_path / "user-templates"))
    packs = templates_mod.discover_templates(include_user=False)
    _assert_four(packs)


def test_site_packages_layout_discovers_four_builtin_packs(
    monkeypatch, tmp_path: Path
) -> None:
    site = tmp_path / "site-packages"
    module_file = site / "anonymizer" / "anonymize" / "templates.py"
    _copy_builtins(site / "anonymizer" / "templates" / "builtin")
    _point_at_layout(monkeypatch, module_file, frozen_root=None)
    monkeypatch.setenv("ANONYMIZER_TEMPLATES", str(tmp_path / "user-templates"))
    packs = templates_mod.discover_templates(include_user=False)
    _assert_four(packs)
    builtin = site / "anonymizer" / "templates" / "builtin"
    assert {pack.path.resolve() for pack in packs} == {
        (builtin / name).resolve() for name in BUILTIN_FILES
    }


def test_frozen_layout_without_bundled_yaml_finds_no_builtins(
    monkeypatch, tmp_path: Path
) -> None:
    meipass = tmp_path / "_MEI12345"
    module_file = meipass / "anonymizer" / "anonymize" / "templates.py"
    _point_at_layout(monkeypatch, module_file, frozen_root=meipass)
    monkeypatch.setenv("ANONYMIZER_TEMPLATES", str(tmp_path / "user-templates"))
    # Repo tree still has the four files. Frozen __file__ must not fall back to it.
    assert any(SRC_BUILTIN.glob("*.yaml"))
    packs = templates_mod.discover_templates(include_user=False)
    assert packs == []


def test_frozen_layout_discovers_bundled_builtin_packs(
    monkeypatch, tmp_path: Path
) -> None:
    meipass = tmp_path / "_MEI12345"
    module_file = meipass / "anonymizer" / "anonymize" / "templates.py"
    builtin = meipass / "anonymizer" / "templates" / "builtin"
    _copy_builtins(builtin)
    _point_at_layout(monkeypatch, module_file, frozen_root=meipass)
    monkeypatch.setenv("ANONYMIZER_TEMPLATES", str(tmp_path / "user-templates"))
    packs = templates_mod.discover_templates(include_user=False)
    _assert_four(packs)
    assert {pack.path.resolve() for pack in packs} == {
        (builtin / name).resolve() for name in BUILTIN_FILES
    }
