"""Peer discovery with multi-provider fallback chain.

Adapted for Vitta-Mantri package (engine.fundamental). No internal
package dependencies — only stdlib + yfinance.

Usage:
    from engine.fundamental.peer_discovery import discover_peers, PeerDiscoveryResult

    result = discover_peers(
        name="Reliance",
        industry="Oil & Gas Refining & Marketing",
        required_min=2,
        existing_user_peers=None,
    )

Public API
----------
discover_peers()              -> PeerDiscoveryResult
validate_tickers(tickers)     -> tuple[list[str], list[str]]
validate_manual_peers()       -> PeerDiscoveryResult
build_industry_map()          -> dict (static fallback index)
llm_call()                    -> str
configured_providers()        -> list[str]
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, field
from typing import Any

try:
    import yfinance as yf
except ImportError:  # pragma: no cover
    sys.exit("pip install yfinance")


# yfinance logs HTTP 404s and similar transient failures straight to stderr.
# We validate/handle failures explicitly, so keep the logger quiet.
for _logger_name in (
    "yfinance",
    "yfinance.data",
    "yfinance.ticker",
    "yfinance.scrapers",
    "yfinance.scrapers.quote",
    "yfinance.scrapers.history",
):
    _logger = logging.getLogger(_logger_name)
    _logger.setLevel(logging.CRITICAL)
    _logger.propagate = False


# --------------------------------------------------------------------- constants

VALID_SUFFIXES = {".NS", ".BO"}

# Industry map keyed by lowercase yahoo-industry strings, pointing at NSE
# tickers known to belong to that business segment. Kept small and hand-
# curated — only sectors where peer-group accuracy matters are included.
_INDUSTRY_MAP: dict[str, list[str]] = {
    "textile manufacturing": ["KPRMILL", "TRIDENT", "RML", "GICRETEXTILE"],
    "information technology services": ["INFY", "WIPRO", "TCS.NS", "HCLTECH.NS",
                                        "TECHM", "LTI", "MPHASIS.NS"],
    "oil gas refining & marketing": ["IOC", "BPCL", "HPCL", "ONGC", "IOCL"],
    "banking private": ["ICICIBANK", "KOTAKBANK", "AXISSBANK", "IDFCFIRSTBANK",
                        "FEDERALBNK"],
    "banking public": ["SBI", "PNB", "BankOfBaroda", "CANBK", "UNIONBANK"],
    "pharmaceuticals": ["SUNPHARMA", "CIPLA", "DRREDDY", "LUPIN", "AUROPHARMA",
                       "DIVISLAB"],
    "cement concrete products": ["ULTRACEMCO", "SHREECEM", "ACC", "RAMCOCEM",
                                 "APOLLO"],
    "auto components": ["M&M", "BAJAJ-AUTO", "EICHERMOT", "TVSMOTOR", "BOSCHLTD"],
    "consumer electronics": ["SONACOMS", "PHILIPS", "BPL", "VideoCon"],
    "home improvement": ["BERGEPAINT", "ASIANPAINT", "INDIGO PAINTS"],
}


# ------------------------------------------------------------------- data class
@dataclass
class PeerDiscoveryResult:
    """Immutable snapshot of one peer-discovery attempt."""

    peers: list[str] = field(default_factory=list)
    source: str = ""           # manual | nara | openrouter | opencode | industry | none
    validated_count: int = 0   # peers that survived yfinance validation
    provider_used: str | None = None
    warnings: list[str] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)


# ------------------------------------------------------------------ validators
def _normalize_suffix(ticker: str, default_suffix: str = ".NS") -> str:
    t = ticker.strip().upper()
    for sfx in VALID_SUFFIXES:
        if t.endswith(sfx):
            return t
    return t + default_suffix


def validate_tickers(tickers: list[str]) -> tuple[list[str], list[str]]:
    """Return (valid, invalid) ticker lists after yfinance probe."""
    valid: list[str] = []
    invalid: list[str] = []
    for raw in tickers:
        normalized = _normalize_suffix(raw)
        try:
            info = yf.Ticker(normalized).info or {}
            if info.get("shortName") or info.get("longName"):
                valid.append(normalized)
            else:
                invalid.append(normalized)
        except Exception:
            invalid.append(normalized)
    return valid, invalid


def validate_manual_peers(
    tickers: list[str],
    default_suffix: str = ".NS",
) -> PeerDiscoveryResult:
    """Validate user-supplied peers and report every dropped ticker."""
    result = PeerDiscoveryResult()
    raw = [t.strip() for t in tickers if t and t.strip()]
    if not raw:
        result.source = "none"
        result.warnings.append("no manual peers supplied")
        return result

    normalized: list[str] = []
    seen: set[str] = set()
    for t in raw:
        n = _normalize_suffix(t, default_suffix)
        if n not in seen:
            seen.add(n)
            normalized.append(n)

    valid, invalid = validate_tickers(normalized)
    result.peers = valid
    result.validated_count = len(valid)
    result.source = "manual"
    result.provider_used = "user"
    for i in invalid:
        result.warnings.append(f"user peer '{i}' not found via yfinance — dropped")
    result.diagnostics.append(
        f"manual peers: {len(valid)} valid, {len(invalid)} rejected"
    )
    if not valid:
        result.warnings.append("no manual peers validated; Gate 4 will be UNKNOWN")
    elif len(valid) < 2:
        result.warnings.append(
            f"only {len(valid)} manual peer validated; Gate 4 uses a single-peer average"
        )
    return result


# -------------------------------------------------------------------- LLM calls
def _parse_response(out: dict) -> str:
    if "choices" in out:
        choice = (out.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        content = message.get("content")
        if content is None or not str(content).strip():
            finish = choice.get("finish_reason")
            raise ValueError(f"LLM returned empty content (finish_reason={finish})")
        return str(content).strip()
    if "content" in out and isinstance(out["content"], list):
        parts = []
        for block in out["content"]:
            if isinstance(block, dict):
                parts.append(block.get("text", ""))
            else:
                parts.append(str(block))
        text = " ".join(parts).strip()
        if text:
            return text
    if "error" in out:
        raise ValueError(f"LLM error: {str(out['error'])[:200]}")
    raise ValueError(f"unrecognised response shape: {out!r}")


def _provider_candidates() -> list[dict[str, Any]]:
    """Build the ordered provider chain: NaraRouter -> OpenRouter -> OpenCode."""
    candidates: list[dict[str, Any]] = []
    nara_key = os.environ.get("NARAROUTER_API_KEY", "").strip()
    nara_base = (os.environ.get("NARAROUTER_BASE_URL") or
                 "https://router.bynara.id").rstrip("/")
    nara_model = (os.environ.get("NARAROUTER_MODEL") or
                  "agnes-2.5-flash").strip().strip("\"'").strip()
    or_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    or_model = (os.environ.get("OPENROUTER_MODEL") or
                "z-ai/glm-5.3:free").strip()
    opencode_key = (os.environ.get("OPENCODE_API_KEY") or
                    os.environ.get("OPENCODE_ZEN_API_KEY") or "").strip()
    opencode_model = os.environ.get("OPENCODE_MODEL", "").strip()

    if nara_key:
        candidates.append({
            "base": nara_base,
            "key": nara_key,
            "model": nara_model,
            "name": "nara",
            "kind": "http",
            "endpoint": "/v1/messages",
            "headers": {
                "x-api-key": nara_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
        })
    if or_key:
        candidates.append({
            "base": "https://openrouter.ai",
            "key": or_key,
            "model": or_model,
            "name": "openrouter",
            "kind": "http",
            "endpoint": "/api/v1/chat/completions",
            "headers": {
                "Authorization": f"Bearer {or_key}",
                "Content-Type": "application/json",
            },
        })

    # Third fallback: OpenCode models.
    opencode_cli = shutil.which("opencode")
    if opencode_cli:
        cli_model = opencode_model or "opencode/deepseek-v4.1-flash-free"
        if "/" not in cli_model:
            cli_model = f"opencode/{cli_model}"
        candidates.append({
            "name": "opencode",
            "kind": "opencode_cli",
            "command": opencode_cli,
            "model": cli_model,
        })
    elif opencode_key:
        http_model = opencode_model or "glm-5.3"
        if http_model.startswith("opencode/"):
            http_model = http_model.split("/", 1)[1]
        candidates.append({
            "base": "https://opencode.ai/inference",
            "key": opencode_key,
            "model": http_model,
            "name": "opencode",
            "kind": "http",
            "endpoint": "/openai/v1/chat/completions",
            "headers": {
                "Authorization": f"Bearer {opencode_key}",
                "Content-Type": "application/json",
            },
        })
    return candidates


def _configured_providers() -> list[str]:
    return [c["name"] for c in _provider_candidates()]


def configured_providers() -> list[str]:
    """Return the LLM provider names currently available in the fallback chain."""
    return _configured_providers()


def _call_http(c: dict[str, Any], prompt: str, max_tokens: int) -> str:
    payload = json.dumps({
        "model":       c["model"],
        "messages":    [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens":  max_tokens,
    }).encode()
    req = urllib.request.Request(
        f"{c['base']}{c['endpoint']}",
        data=payload,
        headers=c["headers"],
    )
    with urllib.request.urlopen(req, timeout=45) as r:
        out = json.loads(r.read())
    return _parse_response(out)


def _call_opencode_cli(c: dict[str, Any], prompt: str) -> str:
    # OpenCode's default agent has tools enabled; tell it not to use them so a
    # non-interactive run cannot stall on a cancelled web-search/tool permission.
    # Keep it single-line: the CLI argument parsing truncates at newlines on some
    # platforms, which makes the model see an incomplete prompt. On Windows the
    # npm shim is a .cmd file; literal double quotes break cmd.exe argument
    # quoting, so replace them with single quotes.
    flat_prompt = " ".join(prompt.split()).replace('"', "'")
    guarded_prompt = f"Do not use any tools. Answer directly. {flat_prompt}"
    cmd = [
        c["command"], "run",
        "--format", "json",
        "-m", c["model"],
        "--archived",
        guarded_prompt,
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(detail[:300] or f"opencode exited {proc.returncode}")

    texts: list[str] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "text":
            part = event.get("part") or {}
            text = part.get("text")
            if text:
                texts.append(text)
    if texts:
        return "".join(texts).strip()
    # Defensive fallback for plain-text output.
    raw = proc.stdout.strip()
    if not raw:
        raise RuntimeError("opencode returned no text")
    return raw


def llm_call(
    prompt: str,
    max_tokens: int = 60,
    provider: str | None = None,
) -> str:
    """Call NaraRouter, then OpenRouter, then OpenCode. Optionally force one."""
    candidates = _provider_candidates()
    if provider is not None:
        candidates = [c for c in candidates if c["name"] == provider]
        if not candidates:
            raise RuntimeError(f"{provider} provider not configured")

    last_err: Exception | None = None
    for c in candidates:
        try:
            if c["kind"] == "opencode_cli":
                return _call_opencode_cli(c, prompt)
            return _call_http(c, prompt, max_tokens)
        except Exception as e:
            last_err = e
            detail = str(e).replace("\n", " ").strip()
            print(f"   [{c['name']}] call failed: {detail[:200]}", file=sys.stderr)
    raise last_err or RuntimeError("no LLM provider configured")


# Backwards-compatible alias.
_llm_call = llm_call


def llm_find_peers(
    name: str,
    industry: str,
    n: int = 3,
    provider: str | None = None,
) -> list[str]:
    prompt = (
        f"Do not use any tools. Stock: {name}. Industry: {industry}.\n"
        f"List exactly {n} closest listed competitors on NSE/BSE of similar size and business. "
        "Rules: same core business, comparable market cap, exclude the company itself. "
        "Output ONLY a comma-separated list of NSE ticker symbols, nothing else."
    )
    try:
        raw = llm_call(prompt, max_tokens=200, provider=provider)
        tickers = [
            t.strip().upper()
            for t in raw.replace("\n", ",").split(",")
            if t.strip() and len(t.strip()) <= 15
        ]
        if tickers:
            label = provider or "LLM"
            print(f"   {label} peers: {', '.join(tickers)}", file=sys.stderr)
        return tickers[:n]
    except Exception as e:
        detail = str(e).replace("\n", " ").strip()
        print(f"   LLM peer lookup failed: {detail[:200]}", file=sys.stderr)
        return []


# Backwards-compatible alias.
_llm_find_peers = llm_find_peers


def build_industry_map() -> dict[str, list[str]]:
    return dict(_INDUSTRY_MAP)


# --------------------------------------------------------------- entry point
def discover_peers(
    *,
    name: str,
    industry: str,
    required_min: int = 2,
    existing_user_peers: list[str] | None = None,
    default_suffix: str = ".NS",
) -> PeerDiscoveryResult:
    """Run the full fallback chain and return discovered peers."""
    result = PeerDiscoveryResult()
    seen: set[str] = set()

    def dedupe_add(t: str) -> None:
        n = _normalize_suffix(t, default_suffix)
        if n not in seen:
            seen.add(n)
            result.peers.append(n)

    # Step 1 — user-supplied peers
    if existing_user_peers:
        normed = []
        norm_seen: set[str] = set()
        for p in existing_user_peers:
            n = _normalize_suffix(p, default_suffix)
            if n not in norm_seen:
                norm_seen.add(n)
                normed.append(n)
        valid, invalid = validate_tickers(normed)
        for v in valid:
            dedupe_add(v)
        for i in invalid:
            result.warnings.append(f"user peer '{i}' not found via yfinance — dropped")
        result.diagnostics.append(f"user peers: {len(valid)} valid, {len(invalid)} rejected")
        if len(valid) >= required_min:
            result.source = "manual"
            result.validated_count = len(valid)
            result.provider_used = "user"
            return result

    # Steps 2-4 — provider chain in order: NaraRouter -> OpenRouter -> OpenCode
    configured = set(_configured_providers())
    for provider in ("nara", "openrouter", "opencode"):
        if provider not in configured:
            continue
        found = llm_find_peers(name, industry, n=required_min, provider=provider)
        valid_p, _invalid_p = validate_tickers(found)
        for v in valid_p:
            dedupe_add(v)
        result.diagnostics.append(
            f"{provider} returned {len(found)}, {len(valid_p)} valid"
        )
        if len(valid_p) >= required_min:
            result.source = provider
            result.validated_count = len(result.peers)
            result.provider_used = provider
            return result
        if found:
            result.warnings.append(
                f"{provider} returned peers but fewer than {required_min} validated"
            )

    # Step 5 — industry mapping
    ind_key = industry.lower().strip()
    mapped = _INDUSTRY_MAP.get(ind_key)
    if mapped:
        valid_m, _inv_m = validate_tickers(list(mapped))
        for v in valid_m:
            dedupe_add(v)
        result.diagnostics.append(f"industry map hit: {len(valid_m)} valid")
        if len(valid_m) >= required_min:
            result.source = "industry"
            result.validated_count = len(result.peers)
            result.provider_used = "industry"
            return result
        result.warnings.append(
            f"industry map yielded {len(valid_m)} peers (<{required_min})"
        )

    # Final — fall back to whatever we managed
    result.validated_count = len(result.peers)
    if not result.source:
        result.source = "none"
    if len(result.peers) < required_min and result.peers:
        result.warnings.append(
            f"only {len(result.peers)} peer(s) found; need {required_min}"
        )
    elif not result.peers:
        result.warnings.append("no peers discovered through any channel")
    return result
