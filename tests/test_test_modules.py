"""The test modules themselves. Ruff's F811 (redefinition) is off for tests/, so a test parameter
can share a name with a fixture imported from another module; that also lets a second
definition of a function or class silently replace the first, and with it whatever the first
checked. This catches that, at the top level of each module."""

import ast
from collections import Counter
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
MODULES = sorted(TESTS.rglob("*.py"))
DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def defined_twice(source: str) -> list[str]:
    names = Counter(n.name for n in ast.parse(source).body if isinstance(n, DEFINITIONS))
    return sorted(name for name, count in names.items() if count > 1)


def test_a_second_definition_is_caught() -> None:
    source = "def _pages():\n    return 1\n\n\ndef _pages():\n    return 2\n"
    assert defined_twice(source) == ["_pages"]


@pytest.mark.parametrize("module", MODULES, ids=lambda p: str(p.relative_to(TESTS)))
def test_nothing_is_defined_twice(module: Path) -> None:
    assert defined_twice(module.read_text()) == [], module
