"""Static guard for the collection registries in ``db.py``.

A route that reads ``get_data_db()["news_articles"]`` while ``get_data_db()``
does not register that key raises ``KeyError`` at request time and returns 500.
That happened twice in one week (``analysis_sessions`` on 2026-12-05 and
``news_articles`` on 2026-12-08), so this test fails the build when the two
sides drift apart.

The scan covers literal keys reached through ``get_*()["key"]``,
``get_*().get("key")`` and the common alias form::

    collections = get_data_db()
    collections["key"]

Dynamic keys (variables, f-strings) are skipped by design: none exist outside
tests today, and guessing them would produce false positives. ``tools/`` is
excluded because those are manual scripts, not request handlers.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
REGISTRY_GETTERS = {
    "get_db_collections",
    "get_data_db",
    "get_trading_db_collections",
    "get_analyzer_db",
    "get_ml_db_collections",
}
SKIP_DIRS = {
    ".git",
    "__pycache__",
    ".venv",
    "node_modules",
    "tests",
    "tools",
    "data-access-lib",
}


def _read_registries() -> dict[str, list[str]]:
    """Return ``{getter_name: [registered keys]}`` parsed from db.py."""
    tree = ast.parse((REPO_ROOT / "db.py").read_text(encoding="utf-8"))
    registries: dict[str, list[str]] = {}
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or node.name not in REGISTRY_GETTERS:
            continue
        for stmt in node.body:
            if isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Dict):
                registries[node.name] = [
                    key.value
                    for key in stmt.value.keys
                    if isinstance(key, ast.Constant) and isinstance(key.value, str)
                ]
                break
    return registries


def _string_constant(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _getter_call(node: ast.AST) -> str | None:
    """Match a bare ``get_xxx()`` call and return the getter name."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in REGISTRY_GETTERS
        and not node.args
        and not node.keywords
    ):
        return node.func.id
    return None


def _guarded_keys(tree: ast.AST) -> set[tuple[str, str]]:
    """Collect ``(alias, key)`` pairs guarded by ``"key" in alias``."""
    guarded: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        if not any(isinstance(op, ast.In) for op in node.ops):
            continue
        left = _string_constant(node.left)
        if left is None:
            continue
        for comparator in node.comparators:
            if isinstance(comparator, ast.Name):
                guarded.add((comparator.id, left))
    return guarded


class _Scope:
    def __init__(self) -> None:
        self.names: dict[str, str] = {}


class _RegistryScanner:
    def __init__(self, registries: dict[str, list[str]], guarded: set[tuple[str, str]]):
        self._registries = registries
        self._guarded = guarded
        self.problems: list[str] = []

    def scan_module(self, tree: ast.Module, rel_path: str) -> list[str]:
        self._visit_body(tree.body, [_Scope()], rel_path)
        return self.problems

    def _visit_body(self, stmts: list[ast.stmt], stack: list[_Scope], path: str) -> None:
        for stmt in stmts:
            self._visit(stmt, stack, path)

    def _resolve(self, name: str, stack: list[_Scope]) -> str | None:
        for scope in reversed(stack):
            if name in scope.names:
                return scope.names[name]
        return None

    def _check(
        self,
        getter: str,
        key: str,
        node: ast.AST,
        path: str,
        alias: str | None = None,
    ) -> None:
        registered = self._registries.get(getter)
        if registered is None or key in registered:
            return
        if alias is not None and (alias, key) in self._guarded:
            return
        self.problems.append(
            f"{path}:{getattr(node, 'lineno', '?')}: {getter}[{key!r}] is not registered in db.py"
        )

    def _visit(self, node: ast.AST, stack: list[_Scope], path: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            stack.append(_Scope())
            self._visit_body(node.body, stack, path)
            stack.pop()
            return

        if isinstance(node, ast.Lambda):
            stack.append(_Scope())
            self._visit(node.body, stack, path)
            stack.pop()
            return

        if isinstance(node, ast.Assign):
            getter = _getter_call(node.value)
            for target in node.targets:
                if isinstance(target, ast.Name):
                    if getter is not None:
                        stack[-1].names[target.id] = getter
                    else:
                        stack[-1].names.pop(target.id, None)
            self._visit(node.value, stack, path)
            return

        if isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name):
                stack[-1].names.pop(node.target.id, None)
            if node.value is not None:
                self._visit(node.value, stack, path)
            return

        if isinstance(node, ast.Subscript):
            base = node.value
            key = _string_constant(node.slice)
            getter = _getter_call(base)
            alias = None
            if getter is None and isinstance(base, ast.Name):
                getter = self._resolve(base.id, stack)
                alias = base.id
            if getter is not None and key is not None:
                self._check(getter, key, node, path, alias)
            self._visit(base, stack, path)
            if key is None:
                self._visit(node.slice, stack, path)
            return

        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
        ):
            base = node.func.value
            getter = _getter_call(base)
            alias = None
            if getter is None and isinstance(base, ast.Name):
                getter = self._resolve(base.id, stack)
                alias = base.id
            if getter is not None and node.args:
                key = _string_constant(node.args[0])
                if key is not None:
                    self._check(getter, key, node, path, alias)
            for child in ast.iter_child_nodes(node):
                self._visit(child, stack, path)
            return

        for child in ast.iter_child_nodes(node):
            self._visit(child, stack, path)


def _python_files() -> list[Path]:
    files: list[Path] = []
    for path in sorted(REPO_ROOT.rglob("*.py")):
        rel = path.relative_to(REPO_ROOT)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        files.append(path)
    return files


@pytest.mark.unit
def test_registry_getters_are_present() -> None:
    registries = _read_registries()
    assert set(registries) == REGISTRY_GETTERS, (
        "db.py registry getters changed; update REGISTRY_GETTERS in this test. "
        f"Found: {sorted(registries)}"
    )


@pytest.mark.unit
def test_registries_have_no_duplicate_keys() -> None:
    for getter, keys in _read_registries().items():
        duplicates = sorted({key for key in keys if keys.count(key) > 1})
        assert not duplicates, f"{getter} registers duplicate keys: {duplicates}"


@pytest.mark.unit
def test_registry_references_are_registered() -> None:
    registries = _read_registries()
    problems: list[str] = []
    for path in _python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = str(path.relative_to(REPO_ROOT))
        scanner = _RegistryScanner(registries, _guarded_keys(tree))
        problems.extend(scanner.scan_module(tree, rel))

    assert not problems, (
        "Collection keys used by request code are missing from db.py registries:\n"
        + "\n".join(problems)
    )
