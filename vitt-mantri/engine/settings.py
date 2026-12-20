"""Watch-contract loader.

Precedence: $VM_CONFIG env var, then the Hermes vitta-mantri contract,
then a repo-local vitta_config.json. Missing/broken config -> empty dict;
universe.py stays the fallback so the app never hard-fails on config.
"""

import json
import os
import sys
from pathlib import Path


def _candidates():
    out = []
    env = os.environ.get("VM_CONFIG")
    if env:
        out.append(Path(env))
    if sys.platform == "win32":
        out.append(Path.home() / "AppData/Local/hermes/vitta-mantri/config.json")
    else:
        out.append(Path.home() / ".hermes/vitta-mantri/config.json")
    out.append(Path(__file__).resolve().parent.parent / "vitta_config.json")
    return out


def load():
    for path in _candidates():
        try:
            if path.is_file():
                return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return {}


CFG = load()


def watchlist_tickers():
    out = set()
    wl = CFG.get("watchlist") or {}
    for v in wl.values():
        if isinstance(v, list):
            out.update(t.strip().upper() for t in v if isinstance(t, str))
    return out


def indices():
    out = []
    for v in (CFG.get("indices") or {}).values():
        if isinstance(v, list):
            out.extend(v)
    return out


def macro_trackers():
    v = CFG.get("macro_trackers")
    return v if isinstance(v, list) else []
