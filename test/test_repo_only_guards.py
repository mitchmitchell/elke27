"""Guards that need the git checkout, so the sdist leaves this module out.

``devtools/ratchet.py`` compares the review tables with ``git merge-base
origin/main HEAD``, which an unpacked sdist cannot answer. The exclude guard here
reads files the sdist already drops. Every ``test/test_repo_only_*.py`` module
must be listed in ``[tool.hatch.build.targets.sdist] exclude``, as the last test
checks.
"""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

from test.helpers.sdist import (
    MANIFEST_FILE,
    expected_sdist_exclude,
    manifest_importers,
    repo_only_modules,
    repo_tool_runners,
)

ROOT = Path(__file__).resolve().parent.parent
THIS = Path(__file__).resolve().relative_to(ROOT).as_posix()


def test_review_tables_only_shrink_against_main() -> None:
    """devtools/ratchet.py: no ceiling, allowlist or ignore table grew against main."""
    result = subprocess.run(
        [sys.executable, "devtools/ratchet.py"], cwd=ROOT, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_sdist_exclude_is_the_manifest_its_importers_and_the_repo_only_modules() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    exclude = config["tool"]["hatch"]["build"]["targets"]["sdist"]["exclude"]

    assert THIS in repo_only_modules(ROOT)
    assert "test/test_protocol_manifest_audit.py" in manifest_importers(ROOT, ROOT / "test")
    assert repo_tool_runners(ROOT) <= repo_only_modules(ROOT)
    assert len(exclude) == len(set(exclude))
    assert set(exclude) == expected_sdist_exclude(ROOT)
    assert MANIFEST_FILE in exclude


def test_the_wheel_and_the_sdist_keep_the_public_testing_module() -> None:
    """``elke27_lib.testing`` ships in both; the CI sdist job also builds them and checks."""
    targets = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["hatch"][
        "build"
    ]["targets"]
    assert (ROOT / "src" / "elke27_lib" / "testing.py").is_file()
    assert "src/elke27_lib" in targets["wheel"]["packages"]
    assert not [rule for rule in targets["sdist"]["exclude"] if rule.startswith("src/")]
