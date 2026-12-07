"""Audit tests that read the checked-in manifest, test/protocol_manifest.py.

The manifest and every test module that imports it are left out of the sdist; the
last test here keeps that list complete.
"""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

from test import protocol_manifest
from test.helpers.devtools import load

ROOT = Path(__file__).resolve().parent.parent

extractor = load("extract_doc_fields")


def _imports_manifest(path: Path) -> bool:
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or "", *(alias.name for alias in node.names)]
        if any("protocol_manifest" in name for name in names):
            return True
    return False


def test_manifest_matches_the_reviewed_supplement() -> None:
    assert extractor.REVIEWED_SUPPLEMENT
    for message_type, names in extractor.REVIEWED_SUPPLEMENT.items():
        assert protocol_manifest.DOCUMENTED_FIELDS[message_type] == names


def test_checked_in_manifest_is_exactly_generator_output() -> None:
    path = ROOT / "test" / "protocol_manifest.py"

    rendered = extractor.render_manifest(
        protocol_manifest.DOCUMENTED_FIELDS, protocol_manifest.DOCUMENTED_GROUP_FIELDS
    )

    assert path.read_text(encoding="utf-8") == rendered


def test_manifest_has_field_names_for_every_message_type() -> None:
    fields = protocol_manifest.DOCUMENTED_FIELDS

    assert fields
    for (group, command), names in fields.items():
        assert group and command
        assert names
        assert all(isinstance(name, str) and name for name in names)
    for group, names in protocol_manifest.DOCUMENTED_GROUP_FIELDS.items():
        assert group
        assert names
        assert all(isinstance(name, str) and name for name in names)


def test_system_attribs_lists_burg_supervision_time_in_one_spelling() -> None:
    names = protocol_manifest.DOCUMENTED_FIELDS[("system", "get_attribs")]

    assert "Burg Supervision Time" in names
    assert "BurgSupervision Time" not in names
    matrix = (ROOT / "docs" / "audit" / "field-matrix" / "system_get_attribs.md").read_text(
        encoding="utf-8"
    )
    assert matrix.count("| `Burg Supervision Time` |") == 1
    assert "BurgSupervision" not in matrix


def test_manifest_and_its_importers_are_left_out_of_the_package_and_sdist() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    targets = config["tool"]["hatch"]["build"]["targets"]
    importers = {
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "test").rglob("*.py")
        if _imports_manifest(path)
    }

    assert not (ROOT / "src" / "elke27_lib" / "protocol_manifest.py").exists()
    assert (ROOT / "test" / "protocol_manifest.py").is_file()
    assert targets["wheel"]["packages"] == ["src/elke27_lib"]
    assert "test/test_protocol_manifest_audit.py" in importers
    assert set(targets["sdist"]["exclude"]) == {"test/protocol_manifest.py", *importers}
