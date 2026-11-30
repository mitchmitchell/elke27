"""More Decision 55 probes for #169: leftover ELK006 edges after test_d55_probes_169.py."""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest

from test.helpers.devtools import load

loopcheck = load("loopcheck")

EXPECTED_REASON_KEYS = frozenset(
    {
        "ignore",
        "extend-ignore",
        "per-file-ignores",
        "extend-per-file-ignores",
        "exclude",
        "extend-exclude",
        "comment_exclude",
        "external",
        "omit",
        "norecursedirs",
        "filterwarnings",
        "ignore-words-list",
        "skip",
    }
)


def test_reason_keys_match_the_documented_set() -> None:
    assert loopcheck.TOML_REASON_KEYS == EXPECTED_REASON_KEYS


def test_nested_array_does_not_close_the_outer_reason_array(tmp_path: Path) -> None:
    toml = tmp_path / "c.toml"
    toml.write_text(
        "extend-exclude = [\n"
        '    ["inner",\n'
        '        "vendored.py", # vendored upstream; do not edit\n'
        "    ],\n"
        '    "after.py", # vendored upstream; do not edit\n'
        "]\n"
        "select = [\n"
        '    ["E", "F"], # not a suppression key\n'
        '    "B", # not a suppression key\n'
        "]\n",
        encoding="utf-8",
    )
    source = toml.read_text(encoding="utf-8")
    assert tomllib.loads(source)["extend-exclude"] == [["inner", "vendored.py"], "after.py"]
    assert loopcheck.disallowed_comments(toml, source) == [
        (8, "# not a suppression key"),
        (9, "# not a suppression key"),
    ]


def test_bracket_inside_a_string_does_not_change_array_depth(tmp_path: Path) -> None:
    toml = tmp_path / "c.toml"
    toml.write_text(
        'exclude = [\n    "a]", # vendored upstream; do not edit\n    "[b", # vendored upstream code\n]\n'
        'select = ["E"]  # not a suppression key\n',
        encoding="utf-8",
    )
    source = toml.read_text(encoding="utf-8")
    assert tomllib.loads(source)["exclude"] == ["a]", "[b"]
    assert loopcheck.disallowed_comments(toml, source) == [(5, "# not a suppression key")]


EXPECTED_EXCLUDE = {
    "devtools/extract_doc_fields.py",
    "src/elke27_lib/handlers",
    "src/elke27_lib/protocol_manifest.py",
    "test/fixtures",
    "test/helpers/panel_simulator.py",
    "test/test_extract_doc_fields.py",
}


def test_legacy_comment_exclude_is_the_documented_set() -> None:
    root = Path(__file__).resolve().parent.parent
    config = loopcheck.Config.load(root / "pyproject.toml")
    got = {path.relative_to(root).as_posix() for path in config.comment_exclude}
    assert got == EXPECTED_EXCLUDE


def test_suppression_regex_consumes_every_named_code() -> None:
    text = "# noqa: BLE001, SLF001 -- both reach the legacy seam"
    match = loopcheck.SUPPRESSION_RE.match(text)
    assert match is not None
    assert match.end() >= text.index("SLF001") + len("SLF001")


def test_deleted_file_hunks_are_not_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "merge-base":
            return subprocess.CompletedProcess(cmd, 0, "abc\n", "")
        if cmd[1] == "diff":
            return subprocess.CompletedProcess(
                cmd,
                0,
                "+++ /dev/null\n@@ -1,2 +1,2 @@\n+++ b/src/a.py\n@@ -1 +1,1 @@\n",
                "",
            )
        raise AssertionError(cmd)

    monkeypatch.setattr(loopcheck.subprocess, "run", fake)
    changed = loopcheck.changed_lines(tmp_path, "main")
    assert isinstance(changed, dict)
    assert list(changed) == ["src/a.py"]
