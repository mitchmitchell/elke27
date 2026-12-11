"""Tests for test/helpers/sdist.py, the scans behind the sdist exclude guards."""

from __future__ import annotations

from pathlib import Path

import pytest

from test.helpers.sdist import (
    expected_sdist_exclude,
    imports_manifest,
    manifest_importers,
    repo_only_modules,
    repo_tool_runners,
    runs_repo_tool,
)


def _write(root: Path, rel: str, source: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "source",
    [
        "from test import protocol_manifest\n",
        "import test.protocol_manifest\n",
        "from test.protocol_manifest import DOCUMENTED_FIELDS\n",
        "import importlib\nm = importlib.import_module('test.protocol_manifest')\n",
        "from importlib import import_module\nm = import_module('test.protocol_manifest')\n",
        "m = __import__('test.protocol_manifest')\n",
        "import importlib\nm = importlib.import_module(name='test.protocol_manifest')\n",
        "import importlib.util\ns = importlib.util.find_spec('test.protocol_manifest')\n",
        (
            "import importlib.util\nfrom pathlib import Path\n"
            "s = importlib.util.spec_from_file_location('m', Path('test') / 'protocol_manifest.py')\n"
        ),
    ],
)
def test_every_import_form_of_the_manifest_is_found(tmp_path: Path, source: str) -> None:
    assert imports_manifest(_write(tmp_path, "probe.py", source))


@pytest.mark.parametrize(
    "source",
    [
        "NAME = 'protocol_manifest'\n",
        "print('test.protocol_manifest')\n",
        "import importlib\nm = importlib.import_module('test.helpers.sdist')\n",
        '"""Reads test/protocol_manifest.py."""\n',
    ],
)
def test_strings_outside_an_import_are_not_manifest_imports(tmp_path: Path, source: str) -> None:
    assert not imports_manifest(_write(tmp_path, "probe.py", source))


def test_runs_repo_tool_needs_the_exact_script_path(tmp_path: Path) -> None:
    runner = _write(tmp_path, "a.py", "run(['python', 'devtools/ratchet.py'], cwd='.')\n")
    mention = _write(tmp_path, "b.py", '"""devtools/ratchet.py: tables only shrink."""\n')
    table = _write(tmp_path, "c.py", "TOOLS = ('devtools/ratchet.py',)\n")
    other = _write(tmp_path, "d.py", "run(['python', 'devtools/ratchet.py.bak'])\n")

    assert runs_repo_tool(runner)
    assert not runs_repo_tool(mention)
    assert not runs_repo_tool(table)
    assert not runs_repo_tool(other)


def test_expected_exclude_lists_manifest_importers_and_repo_only_modules(tmp_path: Path) -> None:
    _write(tmp_path, "test/protocol_manifest.py", "DOCUMENTED_FIELDS = {}\n")
    _write(tmp_path, "test/test_a.py", "from test import protocol_manifest\n")
    _write(
        tmp_path,
        "test/test_b.py",
        "import importlib\nimportlib.import_module('test.protocol_manifest')\n",
    )
    _write(tmp_path, "test/test_c.py", "import os\n")
    _write(tmp_path, "test/test_repo_only_git.py", "run(['devtools/ratchet.py'])\n")
    _write(tmp_path, "test/test_d.py", "run(['devtools/ratchet.py'])\n")
    _write(tmp_path, "src/pkg/mod.py", "from test import protocol_manifest\n")

    assert manifest_importers(tmp_path, tmp_path / "test") == {"test/test_a.py", "test/test_b.py"}
    assert manifest_importers(tmp_path, tmp_path / "src") == {"src/pkg/mod.py"}
    assert repo_only_modules(tmp_path) == {"test/test_repo_only_git.py"}
    assert repo_tool_runners(tmp_path) == {"test/test_repo_only_git.py", "test/test_d.py"}
    assert expected_sdist_exclude(tmp_path) == {
        "test/protocol_manifest.py",
        "test/test_a.py",
        "test/test_b.py",
        "test/test_repo_only_git.py",
    }


def test_repo_tool_runners_include_nested_helpers_and_non_test_modules(tmp_path: Path) -> None:
    """A ratchet runner in a helper or sub-package is still found, so it cannot hide from the guard."""
    _write(tmp_path, "test/helpers/git_tools.py", "run(['devtools/ratchet.py'])\n")
    _write(tmp_path, "test/sub/test_nested.py", "run(['devtools/ratchet.py'])\n")
    _write(tmp_path, "test/conftest.py", "run(['devtools/ratchet.py'])\n")
    _write(tmp_path, "test/test_top.py", "import os\n")

    assert repo_tool_runners(tmp_path) == {
        "test/helpers/git_tools.py",
        "test/sub/test_nested.py",
        "test/conftest.py",
    }
