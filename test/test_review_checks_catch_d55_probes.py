"""Decision 55 probes for #165: catchcheck forms, findings and CLI exit codes."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from test.helpers.devtools import load

catchcheck = load("catchcheck")

TODAY = dt.date(2026, 11, 24)


@pytest.mark.parametrize(
    ("source", "count"),
    [
        ("import contextlib as cl\nwith cl.suppress(OSError):\n    f()\n", 1),
        ("with self.stack.suppress(OSError):\n    f()\n", 0),
        ("import contextlib\nwith contextlib.suppress():\n    f()\n", 1),
        ("try:\n    f()\nexcept OSError:\n    ...\n", 1),
        ("try:\n    f()\nexcept:\n    pass\n", 1),
    ],
    ids=["module-alias", "attribute-chain", "no-args", "ellipsis-body", "bare-except"],
)
def test_each_form_count(source: str, count: int) -> None:
    assert len(catchcheck.sites(source, TODAY)) == count


@pytest.mark.parametrize(
    ("source", "count"),
    [
        ("obj.suppress(OSError)\n", 0),
        ("with self.stack.suppress(OSError):\n    f()\n", 0),
        ("self.contextlib.suppress(OSError)\n", 0),
        ("import contextlib\ncontextlib.closing(x)\n", 0),
        ("import contextlib as cl\ncl.nullcontext()\n", 0),
        ("contextlib.suppress(OSError)\n", 1),
        ("import contextlib as cl\nwith cl.suppress(OSError):\n    f()\n", 1),
        ("def f():\n    import contextlib as c2\n    with c2.suppress(OSError):\n        g()\n", 1),
    ],
    ids=[
        "other-object",
        "attribute-chain",
        "nested-name",
        "closing",
        "alias-other-call",
        "no-import",
        "alias",
        "local-alias",
    ],
)
def test_only_contextlib_suppress_counts(source: str, count: int) -> None:
    """#190: an attribute call counts only as ``suppress`` on the contextlib module or an alias."""
    assert len(catchcheck.sites(source, TODAY)) == count


@pytest.mark.parametrize(
    "source",
    [
        "import os\nos.suppress(OSError)\n",
        "import os as cl\ncl.suppress(OSError)\n",
        "import contextlib, os\nos.suppress(OSError)\n",
    ],
    ids=["other-module", "other-module-alias", "mixed-import"],
)
def test_only_a_contextlib_import_makes_a_module_alias(source: str) -> None:
    """#190: an import of any module but contextlib must not make its name a suppress receiver."""
    assert catchcheck.sites(source, TODAY) == []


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
