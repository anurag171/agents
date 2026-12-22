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


# ---------------------------------------------------------------------------
# Bundle-size guards.
#
# Vercel rejected the deploy with:
#   "Total bundle size (519.21 MB) exceeds the maximum function size (500 MB)"
# Cause: requirements.txt carried the Streamlit stack (streamlit -> pyarrow,
# pydeck, pillow; plus altair, sqlalchemy, fastapi[standard]) that only the
# local dashboards use. The deployed code (app.py, api/, engine/) never
# imports any of them, so they belong in requirements-dev.txt.
# ---------------------------------------------------------------------------

ROOT = API.parent

DEV_ONLY_HEAVY = {
    "streamlit",
    "altair",
    "pyarrow",
    "pydeck",
    "pillow",
    "narwhals",
    "sqlalchemy",
    "fastapi",
    "uvicorn",
    "starlette",
}


def _requirement_names(path: Path) -> set[str]:
    import re

    names: set[str] = set()
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        name = re.split(r"[<>=!~\[; ]", line)[0].strip()
        if name:
            names.add(name.lower().replace("_", "-"))
    return names


def test_runtime_requirements_stay_lean():
    names = _requirement_names(ROOT / "requirements.txt")
    assert "flask" in names and "yfinance" in names, "runtime deps missing"
    offenders = sorted(names & DEV_ONLY_HEAVY)
    assert not offenders, (
        "Dev-only heavy packages leaked back into the Vercel runtime "
        "requirements.txt (bundle must stay < 500 MB): " + ", ".join(offenders)
        + ". Move them to requirements-dev.txt."
    )


def test_vercelignore_excludes_local_venv_and_env():
    path = ROOT / ".vercelignore"
    assert path.is_file(), ".vercelignore missing; local .venv (~455 MB) would upload"
    lines = {
        ln.strip()
        for ln in path.read_text(encoding="utf-8-sig").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    }
    for needed in (".venv/", ".env", "**/__pycache__/"):
        assert needed in lines, f".vercelignore must exclude {needed}"


def test_requirements_have_no_utf8_bom():
    """PowerShell 5's `Set-Content -Encoding utf8` prepends a BOM; pip chokes on it:
    "could not parse requirements.txt: Unexpected '\\ufeff', expected '-c', '-e', '-r'..."
    """
    for name in ("requirements.txt", "requirements-dev.txt"):
        raw = (ROOT / name).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{name} starts with a UTF-8 BOM"
        assert not raw.startswith(b"\xff\xfe") and not raw.startswith(b"\xfe\xff"), (
            f"{name} is UTF-16; write it as UTF-8 without BOM"
        )
