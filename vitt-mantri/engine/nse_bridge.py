"""Bridge to the local `stock-nse-india` server (Node/TypeScript package).

This module runs a lightweight Node sub-process that uses the installed
`NseIndia` class directly and prints JSON back to Python.

Requirements:
  - The server package lives at C:/agents/agents/stock-nse-india
  - `npm start` (or the package itself) must be available.
  - Node binary is in PATH (standard).
"""

import json
import subprocess
import os
from typing import Optional, Dict, Any, List

REPO_DIR = os.getenv("STOCK_NSE_DIR", "C:/agents/agents/stock-nse-india")


def _run_js(script: str) -> Any:
    cmd = ["node", "-e", script]
    # Set working directory to the repo so `require('stock-nse-india')` resolves.
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        cwd=REPO_DIR,
        timeout=45,
    )
    # Some methods print to stdout even on success; we take stdout.
    stdout = result.stdout.strip()
    # If stdout starts with JSON (starts with { or [), parse directly.
    if stdout.startswith("{") or stdout.startswith("["):
        return json.loads(stdout)
    # Otherwise treat the whole stdout as a JSON array/object if it contains braces.
    try:
        return json.loads(stdout)
    except json.JSONDecodeError:
        # If there's an error, return the raw stdout (for debugging).
        return stdout if stdout else None


def get_all_symbols() -> List[str]:
    """Return list of ticker symbols (e.g., 'RELIANCE', 'TCS')."""
    script = r"""
    const { NseIndia } = require('stock-nse-india');
    const nse = new NseIndia();
    nse.getAllStockSymbols().then(syms => {
        console.log(JSON.stringify(syms || []));
        process.exit(0);
    }).catch(err => {
        console.error(err);
        process.exit(1);
    });
    """
    out = _run_js(script)
    if isinstance(out, list):
        result = []
        for item in out:
            # The package sometimes returns objects with `symbol` or just strings.
            if isinstance(item, str):
                result.append(item)
            elif isinstance(item, dict) and "symbol" in item:
                result.append(str(item["symbol"]))
        return result
    # If it returned a dict or unexpected shape, fall back to an empty list.
    return []


def get_stock_details(symbol: str) -> Optional[Dict[str, Any]]:
    script = (
        r"const { NseIndia } = require('stock-nse-india');"
        r"const nse = new NseIndia();"
        f"nse.getEquityDetails('{symbol}').then(d => {{ console.log(JSON.stringify(d || null)); process.exit(0); }}).catch(e => {{ console.error(e); process.exit(1); }});"
    )
    out = _run_js(script)
    # `getEquityDetails` returns a complex object; we only need info/metadata.
    if isinstance(out, dict):
        return out
    return None

def get_market_turnover() -> dict:
    script = r"""const {NseIndia}=require('stock-nse-india');const nse=new NseIndia();nse.getMarketTurnover().then(d=>console.log(JSON.stringify(d||{}))).catch(e=>console.error(e.message));"""
    out = _run_js(script)
    return out if isinstance(out, dict) else {}
