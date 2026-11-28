"""Decision 55 probes for #165: catchcheck forms, findings and CLI exit codes."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from test.helpers.devtools import load
from test.helpers.reporter import Reporter

catchcheck = load("catchcheck")

TODAY = dt.date(2026, 11, 24)


@pytest.mark.parametrize(
    "source",
    [
        "import contextlib as cl\nwith cl.suppress(OSError):\n    f()\n",
        "with self.stack.suppress(OSError):\n    f()\n",
        "import contextlib\nwith contextlib.suppress():\n    f()\n",
        "try:\n    f()\nexcept OSError:\n    ...\n",
        "try:\n    f()\nexcept:\n    pass\n",
    ],
    ids=["module-alias", "attribute-chain", "no-args", "ellipsis-body", "bare-except"],
)
def test_each_form_counts_once(source: str) -> None:
    assert len(catchcheck.sites(source, TODAY)) == 1


def test_file_dropped_from_scan_still_fails_until_ceiling_is_lowered() -> None:
    assert catchcheck.findings({}, {"gone.py": 2}) == [
        "gone.py:1 ELK203 count fell to 0; lower CATCH_CEILING from 2"
    ]


def test_every_site_of_a_file_over_its_ceiling_is_listed() -> None:
    found = {"a.py": [(3, "except X swallows the error"), (9, "except Y swallows the error")]}
    assert catchcheck.findings(found, {"a.py": 1}) == [
        "a.py:3 ELK203 except X swallows the error (2 sites, ceiling 1)",
        "a.py:9 ELK203 except Y swallows the error (2 sites, ceiling 1)",
    ]


def _tree(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for base in ("src", "test", "devtools"):
        (root / base).mkdir(parents=True, exist_ok=True)
    return root


SITE = "try:\n    f()\nexcept OSError:\n    pass\n"


def test_baseline_replay_fails_with_exit_1_and_passes_at_equal_counts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    head = _tree(tmp_path / "head", {"src/m.py": SITE + SITE})
    base = _tree(tmp_path / "base", {"src/m.py": SITE})
    assert catchcheck.main(["--root", str(head), "--baseline", str(base)]) == 1
    assert "src/m.py:3 ELK203 except OSError swallows the error (2 sites, ceiling 1)" in (
        capsys.readouterr().out
    )
    assert catchcheck.main(["--root", str(head), "--baseline", str(head)]) == 0


def test_fixtures_are_not_scanned(tmp_path: Path) -> None:
    root = _tree(tmp_path / "r", {"test/fixtures/x.py": SITE, "test/y.py": SITE})
    assert set(catchcheck.scan(root, TODAY)) == {"test/y.py"}


def test_counts_prints_the_table_and_exits_0(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _tree(tmp_path / "r", {"src/m.py": SITE})
    assert catchcheck.main(["--root", str(root), "--counts"]) == 0
    assert capsys.readouterr().out == '    "src/m.py": 1,\n'


def test_reporter_redacts_secret_fields(tmp_path: Path) -> None:
    reporter = Reporter(run_id="run", test_id="t", artifacts_dir=tmp_path, emit_yaml=False)
    record = reporter.emit("step", pin="1234", access_code="9999")
    assert "1234" not in str(record)
    assert "9999" not in str(record)


def test_reporter_summary_ends_with_one_newline_and_keeps_key_order(tmp_path: Path) -> None:
    reporter = Reporter(run_id="run", test_id="t", artifacts_dir=tmp_path, emit_yaml=True)
    reporter.emit("step", zeta=1, alpha=2)
    reporter.finalize()
    text = (tmp_path / "run.summary.yaml").read_text(encoding="utf-8")
    assert text.endswith("\n") and not text.endswith("\n\n")
    assert text.index("run_id") < text.index("test_id") < text.index("record_count")
    assert text.index("zeta") < text.index("alpha")


def test_reporter_only_falls_back_on_yaml_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> str:
        raise ValueError("not a yaml error")

    monkeypatch.setattr("test.helpers.reporter.yaml.safe_dump", boom)
    reporter = Reporter(run_id="run", test_id="t", artifacts_dir=tmp_path, emit_yaml=True)
    reporter.emit("step", value=1)
    with pytest.raises(ValueError, match="not a yaml error"):
        reporter.finalize()
