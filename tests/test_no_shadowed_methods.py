"""A class that defines a method twice silently loses the first one (F40's `_stage` broke dataset merges this way)."""
import ast
from pathlib import Path


def test_no_class_defines_a_method_twice():
    dupes = []
    for f in Path("linkiq").glob("*.py"):
        for cls in (n for n in ast.walk(ast.parse(f.read_text())) if isinstance(n, ast.ClassDef)):
            seen = set()
            for fn in (n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
                if fn.name in seen and not fn.decorator_list:
                    dupes.append(f"{f.name}:{cls.name}.{fn.name}")
                seen.add(fn.name)
    assert not dupes, dupes
