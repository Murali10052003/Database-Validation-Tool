"""Architecture rule: app/comparison/full_data is pure (no I/O, adapters or asyncio)."""

from __future__ import annotations

import ast
from pathlib import Path

import app.comparison.full_data as package

FORBIDDEN_IMPORTS = ("asyncio", "os", "pathlib", "shutil", "socket", "sqlite3", "tempfile",
                     "threading", "subprocess", "app.adapters", "app.services", "app.core.catalog",
                     "app.validators", "app.api")
FORBIDDEN_CALLS = {"open", "print", "input", "exec", "eval"}


def test_no_module_imports_io_adapters_or_asyncio_or_calls_open():
    modules = sorted(Path(package.__file__).parent.glob("*.py"))
    assert len(modules) >= 6
    problems = []
    for path in modules:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                if any(name == bad or name.startswith(bad + ".") for bad in FORBIDDEN_IMPORTS):
                    problems.append(f"{path.name}: imports {name}")
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id in FORBIDDEN_CALLS):
                problems.append(f"{path.name}: calls {node.func.id}()")
            if isinstance(node, (ast.AsyncFunctionDef, ast.Await)):
                problems.append(f"{path.name}: uses async syntax")
    assert not problems, problems
