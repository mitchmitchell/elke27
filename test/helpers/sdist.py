"""Which test files the sdist leaves out, and why.

Three kinds of file are kept out of the sdist by
``[tool.hatch.build.targets.sdist] exclude`` in ``pyproject.toml``:

- ``test/protocol_manifest.py``, the field-name manifest;
- every test module that imports it, by ``import``/``from`` or through
  ``importlib.import_module``, ``__import__``, ``importlib.util.find_spec`` or
  ``importlib.util.spec_from_file_location``;
- repo-only test modules, ``test/test_repo_only_*.py``, which need the git
  checkout. Any test module passing a git-history script from ``REPO_TOOLS`` to
  a call must be one of them; the CI sdist job catches indirect runs.
"""

from __future__ import annotations

import ast
from pathlib import Path

MANIFEST = "protocol_manifest"
MANIFEST_FILE = "test/protocol_manifest.py"
REPO_ONLY_GLOB = "test_repo_only_*.py"
REPO_TOOLS = ("devtools/ratchet.py",)
IMPORT_CALLS = frozenset({"import_module", "__import__", "find_spec", "spec_from_file_location"})


def _call_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _string_args(call: ast.Call) -> list[str]:
    values = [*call.args, *(keyword.value for keyword in call.keywords)]
    return [
        node.value
        for value in values
        for node in ast.walk(value)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]


def imported_names(path: Path) -> set[str]:
    """Module names ``path`` imports, statically or through an importlib-style call."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Call) and _call_name(node.func) in IMPORT_CALLS:
            names.update(_string_args(node))
    return names


def imports_manifest(path: Path) -> bool:
    """Whether ``path`` imports the protocol manifest in any form."""
    return any(MANIFEST in name for name in imported_names(path))


def _relative(root: Path, paths: list[Path]) -> set[str]:
    return {path.relative_to(root).as_posix() for path in paths}


def manifest_importers(root: Path, base: Path) -> set[str]:
    """Python files under ``base`` that import the manifest, relative to ``root``."""
    return _relative(root, [path for path in base.rglob("*.py") if imports_manifest(path)])


def repo_only_modules(root: Path) -> set[str]:
    """The repo-only test modules, relative to ``root``."""
    return _relative(root, sorted((root / "test").glob(REPO_ONLY_GLOB)))


def runs_repo_tool(path: Path) -> bool:
    """Whether ``path`` passes a script from ``REPO_TOOLS`` to a call as a string literal."""
    return any(
        name in REPO_TOOLS
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        for name in _string_args(node)
    )


def repo_tool_runners(root: Path) -> set[str]:
    """Test modules that pass a script from ``REPO_TOOLS`` to a call, relative to ``root``."""
    return _relative(root, [path for path in (root / "test").rglob("*.py") if runs_repo_tool(path)])


def expected_sdist_exclude(root: Path) -> set[str]:
    """The exact sdist exclude list the checkout at ``root`` needs."""
    return {
        MANIFEST_FILE,
        *manifest_importers(root, root / "test"),
        *repo_only_modules(root),
    }
