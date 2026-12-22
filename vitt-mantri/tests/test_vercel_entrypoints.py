from __future__ import annotations

import ast
from pathlib import Path

API = Path(__file__).resolve().parent.parent / "api"

DOC = """Vercel's Python entrypoint detector (packages/python src/entrypoint.ts ->
@vercel/python-analysis findAppOrHandler) accepts only:

  * `app` / `application`: a top-level ASGI or WSGI callable
  * `handler`: a top-level CLASS subclassing BaseHTTPRequestHandler

A top-level `def handler(request)` fails the build with
'Could not find a top-level "app", "application", or "handler"'.
"""


def _valid_entrypoints(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            bases = [b.id for b in node.bases if isinstance(b, ast.Name)]
            if node.name in ("app", "application"):
                found.append(node.name)
            elif node.name == "handler" and any(
                b.endswith("BaseHTTPRequestHandler") for b in bases
            ):
                found.append("handler")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in ("app", "application"):
                found.append(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in ("app", "application"):
                    found.append(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id in ("app", "application"):
                found.append(node.target.id)
    return found


def test_api_functions_declare_vercel_entrypoint():
    files = sorted(p for p in API.glob("*.py") if p.name != "__init__.py")
    assert files, "no api/*.py functions found"
    missing = [p.name for p in files if not _valid_entrypoints(p)]
    assert not missing, DOC + "Missing in: " + ", ".join(missing)
