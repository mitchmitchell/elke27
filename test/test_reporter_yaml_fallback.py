"""The test reporter's summary falls back to JSON when a value is not YAML-representable."""

from __future__ import annotations

import enum
import json
from pathlib import Path

import pytest
import yaml

from test.helpers.reporter import Reporter


class _Color(enum.Enum):
    RED = 1


def _reporter(tmp_path: Path) -> Reporter:
    return Reporter(run_id="run", test_id="t", artifacts_dir=tmp_path, emit_yaml=True)


def test_unrepresentable_value_writes_a_complete_json_summary(tmp_path: Path) -> None:
    reporter = _reporter(tmp_path)
    reporter.emit("step", color=_Color.RED)
    reporter.finalize()
    summary = json.loads((tmp_path / "run.summary.yaml").read_text(encoding="utf-8"))
    assert summary["record_count"] == 1
    assert summary["records"][0]["color"] == "_Color.RED"


def test_plain_values_still_write_yaml(tmp_path: Path) -> None:
    reporter = _reporter(tmp_path)
    reporter.emit("step", value=3)
    reporter.finalize()
    text = (tmp_path / "run.summary.yaml").read_text(encoding="utf-8")
    assert not text.lstrip().startswith("{")
    assert yaml.safe_load(text)["records"][0]["value"] == 3


def test_secret_fields_are_redacted_in_the_record_and_the_artifacts(tmp_path: Path) -> None:
    reporter = _reporter(tmp_path)
    record = reporter.emit("step", pin="1234", access_code="9999")
    reporter.finalize()
    artifacts = [tmp_path / "run.jsonl", tmp_path / "run.summary.yaml"]
    written = [path.read_text(encoding="utf-8") for path in artifacts]
    assert all(written)
    for text in (str(record), *written):
        assert "1234" not in text
        assert "9999" not in text


def test_summary_ends_with_one_newline_and_keeps_key_order(tmp_path: Path) -> None:
    reporter = _reporter(tmp_path)
    reporter.emit("step", zeta=1, alpha=2)
    reporter.finalize()
    text = (tmp_path / "run.summary.yaml").read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert not text.endswith("\n\n")
    assert text.index("run_id") < text.index("test_id") < text.index("record_count")
    assert text.index("zeta") < text.index("alpha")


def test_only_yaml_errors_fall_back_to_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> str:
        raise ValueError("not a yaml error")

    monkeypatch.setattr("test.helpers.reporter.yaml.safe_dump", boom)
    reporter = _reporter(tmp_path)
    reporter.emit("step", value=1)
    with pytest.raises(ValueError, match="not a yaml error"):
        reporter.finalize()
