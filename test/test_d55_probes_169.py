"""Decision 55 probes for #169: ELK006 comment rule edges the PR's own tests leave open."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from test.helpers.devtools import load

loopcheck = load("loopcheck")


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=root,
        check=True,
        capture_output=True,
    )


def _repo(root: Path, files: dict[str, str], ceiling: str, base: str = "HEAD") -> Path:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    cfg = root / "pyproject.toml"
    cfg.write_text(
        "[tool.elke27.loopcheck]\n"
        'comment_paths = ["src"]\n'
        f'comment_diff_base = "{base}"\n'
        f"[tool.elke27.loopcheck.comment_ceiling]\n{ceiling}\n",
        encoding="utf-8",
    )
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    return cfg


def _flagged(cfg: Path) -> list[int]:
    return [f.line for f in loopcheck.check_comments(loopcheck.Config.load(cfg))]


@pytest.mark.parametrize(
    ("text", "line", "allowed"),
    [
        ("#!/usr/bin/env python3", 2, False),
        ("# -*- coding: utf-8 -*-", 1, True),
        ("# -*- coding: utf-8 -*-", 2, True),
        ("# -*- coding: utf-8 -*-", 3, False),
        ("# coding=latin-1", 9, False),
        ("# noqa: BLE001 -- two words", 5, False),
        ("# noqa: BLE001 -- exactly three words", 5, True),
        ("# NOQA: BLE001 -- reason words here", 5, True),
        ("# Type: Ignore[assignment] -- reason words here", 5, True),
        ("# ruff: noqa: E501 -- reason words here", 5, True),
        ("# flake8: noqa: E501 -- reason words here", 5, True),
        ("# pragma: no branch -- reason words here", 5, True),
        ("# Licensed under the MIT License", 5, True),
        ("# <https://example.com/spec>", 5, True),
        ("# note # noqa: BLE001 -- reason words here", 5, False),
    ],
)
def test_comment_allowed_edges(text: str, line: int, allowed: bool) -> None:
    assert loopcheck.comment_allowed(text, line) is allowed


@pytest.mark.parametrize("key", sorted(loopcheck.TOML_REASON_KEYS))
def test_every_reason_key_accepts_a_trailing_reason(tmp_path: Path, key: str) -> None:
    toml = tmp_path / "c.toml"
    toml.write_text(f'{key} = ["a"]  # reason with several words\n', encoding="utf-8")
    assert loopcheck.disallowed_comments(toml, toml.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("key", ["IGNORE", '"ignore"', "tool.Omit"])
def test_reason_key_is_case_and_quote_insensitive(tmp_path: Path, key: str) -> None:
    toml = tmp_path / "c.toml"
    toml.write_text(f'{key} = ["a"]  # reason with several words\n', encoding="utf-8")
    assert loopcheck.disallowed_comments(toml, toml.read_text(encoding="utf-8")) == []


def test_dashed_reason_needs_three_words_after_the_dashes(tmp_path: Path) -> None:
    toml = tmp_path / "c.toml"
    toml.write_text(
        'ignore = ["a"]  # -- two words\nomit = ["b"]  # -- three whole words\n', encoding="utf-8"
    )
    assert loopcheck.disallowed_comments(toml, toml.read_text(encoding="utf-8")) == [
        (1, "# -- two words")
    ]


@pytest.mark.parametrize(
    ("source", "line"), [("x = (\n# stray\n", 2), ("if x:\n    a = 1\n  b = 2\n", 3)]
)
def test_python_source_that_does_not_tokenize_raises(source: str, line: int) -> None:
    with pytest.raises(loopcheck.CommentScanError, match="does not tokenize") as raised:
        loopcheck.disallowed_comments(Path("x.py"), source)
    assert raised.value.line == line


def test_file_that_does_not_tokenize_fails_the_comment_rule(tmp_path: Path) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "x = 1\n", "src/b.py": "y = 2\n"}, "")
    (tmp_path / "src" / "b.py").write_text("y = (\n# stray\n", encoding="utf-8")
    findings = loopcheck.check_comments(loopcheck.Config.load(cfg))
    assert [(f.path, f.line, f.code) for f in findings] == [("src/b.py", 2, "ELK006")]
    assert "cannot scan for comments: does not tokenize" in findings[0].message


def test_baseline_that_does_not_tokenize_fails_the_comment_rule(tmp_path: Path) -> None:
    cfg = _repo(tmp_path / "head", {"src/a.py": "x = 1\n"}, "")
    (tmp_path / "base" / "src").mkdir(parents=True)
    (tmp_path / "base" / "src" / "a.py").write_text("x = (\n", encoding="utf-8")
    findings = loopcheck.check_comments(loopcheck.Config.load(cfg), tmp_path / "base")
    assert [(f.path, f.code) for f in findings] == [("src/a.py", "ELK006")]


def test_comment_counts_cli_fails_on_a_file_that_does_not_tokenize(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "x = (\n"}, "")
    assert loopcheck.main(["--config", str(cfg), "--comment-counts", str(tmp_path / "src")]) == 1
    assert capsys.readouterr().out.startswith("src/a.py:1:1 ELK006 cannot scan for comments")


def test_toml_quote_and_escape_edges(tmp_path: Path) -> None:
    toml = tmp_path / "c.toml"
    toml.write_text(
        "a = \"x\\\"#y\"\nb = 'x # y'\nc = 'C:\\'  # after literal\n",
        encoding="utf-8",
    )
    assert loopcheck.disallowed_comments(toml, toml.read_text(encoding="utf-8")) == [
        (3, "# after literal")
    ]


def test_toml_lines_inside_a_multiline_string_are_not_structure(tmp_path: Path) -> None:
    toml = tmp_path / "c.toml"
    toml.write_text(
        'doc = """\n[tool.ruff.lint.per-file-ignores]\n"""\nx = 1  # five words in this comment\n',
        encoding="utf-8",
    )
    assert loopcheck.disallowed_comments(toml, toml.read_text(encoding="utf-8")) == [
        (4, "# five words in this comment")
    ]


def test_toml_nested_array_does_not_replace_the_table_header(tmp_path: Path) -> None:
    toml = tmp_path / "c.toml"
    toml.write_text(
        "[tool.ruff.lint.per-file-ignores]\n"
        '"a.py" = [\n'
        '    ["x"],\n'
        "]\n"
        '"b.py" = ["E501"]  # thread modules block by design\n',
        encoding="utf-8",
    )
    assert loopcheck.disallowed_comments(toml, toml.read_text(encoding="utf-8")) == []


def test_toml_trailing_comment_on_a_plain_setting_is_not_excused_by_the_next_line(
    tmp_path: Path,
) -> None:
    toml = tmp_path / "c.toml"
    toml.write_text(
        'select = ["E"]  # trailing words on a plain setting\nignore = [\n    "E501",\n]\n',
        encoding="utf-8",
    )
    assert loopcheck.disallowed_comments(toml, toml.read_text(encoding="utf-8")) == [
        (1, "# trailing words on a plain setting")
    ]


@pytest.mark.parametrize(
    "body",
    [
        '[tool.ruff.lint]\n# reason with many words\n\nignore = [\n    "E501",\n]\n',
        'ignore = [\n    # reason with many words\n\n    "E501",\n]\n',
    ],
)
def test_toml_reason_must_sit_directly_above_its_setting(tmp_path: Path, body: str) -> None:
    toml = tmp_path / "c.toml"
    toml.write_text(body, encoding="utf-8")
    assert len(loopcheck.disallowed_comments(toml, toml.read_text(encoding="utf-8"))) == 1


def test_yaml_hash_needs_whitespace_and_quotes_open_after_list_punctuation(
    tmp_path: Path,
) -> None:
    yml = tmp_path / "w.yml"
    yml.write_text(
        "a: b#c\nl:\n  - 'a # b'\nk: ['a # b', 'c # d']\nm: {x: 'p # q'}\n", encoding="utf-8"
    )
    assert loopcheck.disallowed_comments(yml, yml.read_text(encoding="utf-8")) == []


def test_ceiling_findings_are_reported_once_per_comment(tmp_path: Path) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "# old\nx = 1\ny = 2\n"}, '"src/a.py" = 1')
    (tmp_path / "src" / "a.py").write_text("# old\nx = 1\n# new\ny = 2\n", encoding="utf-8")
    assert _flagged(cfg) == [1, 3]


def test_a_file_missing_from_the_ceiling_has_a_ceiling_of_zero(tmp_path: Path) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "# note\nx = 1\n"}, '"src/b.py" = 0')
    assert _flagged(cfg) == [1]


def test_comment_on_an_edited_line_is_flagged_within_the_ceiling(tmp_path: Path) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "x = 1  # keep\ny = 2\n"}, '"src/a.py" = 1')
    (tmp_path / "src" / "a.py").write_text("x = 2  # keep\ny = 2\n", encoding="utf-8")
    assert _flagged(cfg) == [1]


def test_trailing_comment_is_not_blamed_for_an_edit_on_the_next_line(tmp_path: Path) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "x = 1  # keep\ny = 2\n"}, '"src/a.py" = 1')
    (tmp_path / "src" / "a.py").write_text("x = 1  # keep\ny = 3\n", encoding="utf-8")
    assert _flagged(cfg) == []


def test_comment_above_a_line_that_became_blank_is_not_flagged(tmp_path: Path) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "# keep\ny = 2\nx = 1\n"}, '"src/a.py" = 1')
    (tmp_path / "src" / "a.py").write_text("# keep\n\nx = 1\n", encoding="utf-8")
    assert _flagged(cfg) == []


def test_a_long_comment_block_above_an_edited_line_is_flagged(tmp_path: Path) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "# a\n# b\n# c\nx = 1\n"}, '"src/a.py" = 3')
    (tmp_path / "src" / "a.py").write_text("# a\n# b\n# c\nx = 2\n", encoding="utf-8")
    assert _flagged(cfg) == [1, 2, 3]


def test_edit_range_does_not_run_past_the_hunk(tmp_path: Path) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "x = 1\ny = 2\n# keep\nz = 3\n"}, '"src/a.py" = 1')
    (tmp_path / "src" / "a.py").write_text("x = 1\ny = 5\n# keep\nz = 3\n", encoding="utf-8")
    assert _flagged(cfg) == []


def test_changes_are_measured_from_the_merge_base_not_the_base_tip(tmp_path: Path) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "x = 1\n# keep\ny = 2\n"}, '"src/a.py" = 1', base="main")
    _git(tmp_path, "checkout", "-qb", "feature")
    _git(tmp_path, "checkout", "-q", "main")
    (tmp_path / "src" / "a.py").write_text("x = 1\n# keep\ny = 9\n", encoding="utf-8")
    _git(tmp_path, "commit", "-qam", "main moves on")
    _git(tmp_path, "checkout", "-q", "feature")
    assert _flagged(cfg) == []


def test_unknown_diff_base_is_one_finding(tmp_path: Path) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "# keep\nx = 1\n"}, '"src/a.py" = 1', base="nowhere")
    found = loopcheck.check_comments(loopcheck.Config.load(cfg))
    assert [(f.line, f.code) for f in found] == [(1, "ELK006")]
    assert found[0].message.startswith("cannot find the merge-base with nowhere")


def test_failed_git_diff_is_one_finding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "# keep\nx = 1\n"}, '"src/a.py" = 1')
    real = subprocess.run

    def fake(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "diff":
            return subprocess.CompletedProcess(cmd, 128, "", "boom")
        return real(cmd, **kwargs)

    monkeypatch.setattr(loopcheck.subprocess, "run", fake)
    found = loopcheck.check_comments(loopcheck.Config.load(cfg))
    assert [f.message for f in found] == ["git diff failed: boom"]


def test_ceiling_without_comment_paths_checks_nothing(tmp_path: Path) -> None:
    cfg = tmp_path / "pyproject.toml"
    cfg.write_text('[tool.elke27.loopcheck.comment_ceiling]\n"src/a.py" = 2\n', encoding="utf-8")
    assert loopcheck.check_comments(loopcheck.Config.load(cfg)) == []


def test_baseline_tree_supplies_the_ceiling(tmp_path: Path) -> None:
    for name, text in (("head", "# a\n# b\n# c\nx = 1\n"), ("base", "# a\n# b\nx = 1\n")):
        (tmp_path / name / "src").mkdir(parents=True)
        (tmp_path / name / "src" / "a.py").write_text(text, encoding="utf-8")
    cfg = tmp_path / "head" / "pyproject.toml"
    cfg.write_text(
        '[tool.elke27.loopcheck]\ncomment_paths = ["src"]\n'
        '[tool.elke27.loopcheck.comment_ceiling]\n"src/a.py" = 9\n',
        encoding="utf-8",
    )
    config = loopcheck.Config.load(cfg)
    found = loopcheck.check_comments(config, tmp_path / "base")
    assert [f.message[:30] for f in found] == ["comment (3 in file, ceiling 2)"] * 3
    assert len(loopcheck.check_comments(config)) == 1


def test_inline_exclude_and_stale_comment_paths(tmp_path: Path) -> None:
    (tmp_path / "src" / "skip").mkdir(parents=True)
    (tmp_path / "src" / "skip" / "b.py").write_text("# other\n", encoding="utf-8")
    cfg = tmp_path / "pyproject.toml"
    cfg.write_text(
        '[tool.elke27.loopcheck]\ncomment_paths = ["src", "gone"]\ncomment_exclude = ["src/skip"]\n',
        encoding="utf-8",
    )
    config = loopcheck.Config.load(cfg)
    assert loopcheck.check_comments(config) == []
    assert [f.code for f in config.stale_entries()] == ["ELK005"]
    assert "gone" in config.stale_entries()[0].message


def test_ceiling_file_without_the_table_or_with_a_wrong_shape(tmp_path: Path) -> None:
    cfg = tmp_path / "pyproject.toml"
    cfg.write_text(
        '[tool.elke27.loopcheck]\ncomment_paths = ["."]\ncomment_ceiling_file = "c.py"\n',
        encoding="utf-8",
    )
    (tmp_path / "c.py").write_text(
        "COMMENT_CEILING: dict[str, int]\nLEGACY_COMMENT_EXCLUDE = set()\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="has no literal COMMENT_CEILING"):
        loopcheck.Config.load(cfg)
    (tmp_path / "c.py").write_text(
        "COMMENT_CEILING = [1]\nLEGACY_COMMENT_EXCLUDE = set()\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="must be a dict"):
        loopcheck.Config.load(cfg)


def test_check_paths_includes_the_comment_rule(tmp_path: Path) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "# a\nx = 1\n"}, '"src/a.py" = 0')
    config = loopcheck.Config.load(cfg)
    found = loopcheck.check_paths([tmp_path / "src"], config)
    assert [(f.path, f.code) for f in found] == [("src/a.py", "ELK006")]


def test_cli_counts_prints_a_ceiling_table_and_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "# a\n# b\nx = 1\n"}, '"src/a.py" = 2')
    assert loopcheck.main(["--config", str(cfg), "--comment-counts", str(tmp_path / "src")]) == 0
    assert capsys.readouterr().out == '    "src/a.py": 2,\n'


def test_cli_diff_base_flag_overrides_the_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "# keep\nx = 1\n"}, '"src/a.py" = 1', base="main")
    (tmp_path / "src" / "a.py").write_text("# keep\nx = 2\n", encoding="utf-8")
    src = str(tmp_path / "src")
    assert loopcheck.main(["--config", str(cfg), src]) == 1
    capsys.readouterr()
    assert loopcheck.main(["--config", str(cfg), "--comment-diff-base", "HEAD", src]) == 1
    cfg.write_text(cfg.read_text(encoding="utf-8").replace('"main"', '"nowhere"'), encoding="utf-8")
    capsys.readouterr()
    assert loopcheck.main(["--config", str(cfg), "--comment-diff-base", "main", src]) == 1
    assert "cannot find" not in capsys.readouterr().out


def test_cli_baseline_flag_replays_the_rule_against_another_tree(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "# a\nx = 1\n"}, '"src/a.py" = 1')
    base = tmp_path / "old"
    (base / "src").mkdir(parents=True)
    (base / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    src = str(tmp_path / "src")
    assert loopcheck.main(["--config", str(cfg), src]) == 0
    capsys.readouterr()
    assert loopcheck.main(["--config", str(cfg), "--comment-baseline", str(base), src]) == 1
    assert "ceiling 0" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("source", "line"), [('a: "open\n', 2), ("a:\n\tb: 1\n", 2), ("a: b\n  c: d\n", 2)]
)
def test_yaml_the_scanner_rejects_raises(tmp_path: Path, source: str, line: int) -> None:
    with pytest.raises(loopcheck.CommentScanError, match="does not scan as YAML") as raised:
        loopcheck.disallowed_comments(tmp_path / "w.yml", source)
    assert raised.value.line == line


def test_yaml_file_the_scanner_rejects_fails_the_comment_rule(tmp_path: Path) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "x = 1\n", "src/w.yml": "a: 1\n"}, "")
    (tmp_path / "src" / "w.yml").write_text('a: "open  # c\n', encoding="utf-8")
    findings = loopcheck.check_comments(loopcheck.Config.load(cfg))
    assert [(f.path, f.code) for f in findings] == [("src/w.yml", "ELK006")]
    assert "cannot scan for comments: does not scan as YAML" in findings[0].message


@pytest.mark.parametrize(
    ("source", "line"),
    [
        ("a: [1\n", 2),
        ("a: {b\n", 2),
        ("a: [1", 1),
        ("a: {b", 1),
        ("a: [1\nb: 2 # trailing words here\n", 2),
        ("a: {b\nc: 2 # trailing words here\n", 2),
        ("a: [1, {b: 2]\n", 1),
    ],
    ids=[
        "open-bracket",
        "open-brace",
        "open-bracket-no-newline",
        "open-brace-no-newline",
        "comment-after-open-bracket",
        "comment-after-open-brace",
        "mismatched-close",
    ],
)
def test_yaml_that_scans_but_does_not_parse_raises(tmp_path: Path, source: str, line: int) -> None:
    """#192: an unclosed or mismatched flow collection fails closed."""
    with pytest.raises(loopcheck.CommentScanError, match="does not scan as YAML") as raised:
        loopcheck.disallowed_comments(tmp_path / "w.yml", source)
    assert raised.value.line == line


@pytest.mark.parametrize(
    ("source", "comments"),
    [
        ("--- a\n--- b  # c\n", [(2, "# c")]),
        ("a: !secret x  # c\n", [(1, "# c")]),
        ("a: *nope  # c\n", [(1, "# c")]),
    ],
    ids=["multi-document", "custom-tag", "undefined-alias"],
)
def test_yaml_the_parser_accepts_still_reports_comments(
    tmp_path: Path, source: str, comments: list[tuple[int, str]]
) -> None:
    """#192: parsing must not reject multi-document files, custom tags, or undefined aliases."""
    assert loopcheck.disallowed_comments(tmp_path / "w.yml", source) == comments


def test_yaml_file_the_parser_rejects_fails_the_comment_rule(tmp_path: Path) -> None:
    cfg = _repo(tmp_path, {"src/a.py": "x = 1\n", "src/w.yml": "a: 1\n"}, "")
    (tmp_path / "src" / "w.yml").write_text("a: [1\n", encoding="utf-8")
    findings = loopcheck.check_comments(loopcheck.Config.load(cfg))
    assert [(f.path, f.code) for f in findings] == [("src/w.yml", "ELK006")]
    assert "cannot scan for comments: does not scan as YAML" in findings[0].message
