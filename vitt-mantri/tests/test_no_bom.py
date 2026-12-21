from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUFFIXES = {".json", ".txt", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".html"}
SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".merge_backup"}
BOM = b"\xef\xbb\xbf"


def _scan():
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.suffix.lower() in SUFFIXES:
            yield path


def test_no_utf8_bom_in_config_and_templates():
    """A leading UTF-8 BOM breaks strict parsers: Vercel's vercel.json parser
    ("Invalid vercel.json file provided") and pip/uv's requirements parser
    ("could not parse requirements.txt ... expected ... at :1:1"). PowerShell
    5.1 Set-Content -Encoding utf8 writes one, so this is easy to reintroduce.
    Python source is exempt: PEP 263 explicitly allows a BOM.
    """
    bad = []
    for path in _scan():
        with path.open("rb") as fh:
            if fh.read(3) == BOM:
                bad.append(str(path.relative_to(ROOT)))
    assert not bad, (
        "UTF-8 BOM at byte 0 (rewrite as UTF-8 without BOM): " + ", ".join(sorted(bad))
    )
