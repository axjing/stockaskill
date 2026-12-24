"""Shared constants, helpers, and imports for CLI command handlers."""

import argparse
import contextlib
import io
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, TextIO

from config import load_config

load_config()

_DEFAULT_BADGE = "--"
_SCORE_BADGES = [(65, "##"), (35, "==")]
_JSON_STDOUT: Optional[TextIO] = None
_JSON_OUTPUT_PATH: Optional[str] = None


def _is_json_mode(args: argparse.Namespace) -> bool:
    """Return True when CLI was invoked with --json or --format json."""
    return bool(getattr(args, "json", False) or getattr(args, "format", "") == "json")


@contextlib.contextmanager
def json_stdout_guard(enabled: bool, output_path: str = "") -> Iterator[None]:
    """Suppress decorative stdout writes in JSON mode and preserve real stdout."""
    global _JSON_STDOUT, _JSON_OUTPUT_PATH
    prev_out_path = _JSON_OUTPUT_PATH
    _JSON_OUTPUT_PATH = output_path.strip() or None
    if not enabled:
        try:
            yield
        finally:
            _JSON_OUTPUT_PATH = prev_out_path
        return
    prev_out = _JSON_STDOUT
    _JSON_STDOUT = sys.stdout
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            yield
    finally:
        _JSON_STDOUT = prev_out
        _JSON_OUTPUT_PATH = prev_out_path


from data_engine import (  # noqa: E402
    get_etf_pool,
    get_stock_pool,
    is_api_limit_exhausted,
)
from market_regime import analyze_market_regime  # noqa: E402
from report_generator import save_markdown, save_report  # noqa: E402


def _print_api_usage() -> None:
    """Print which upstream APIs are currently rate-limited."""
    if is_api_limit_exhausted():
        print(
            "[INFO] One or more upstream APIs are rate-limited today. "
            "Data shown is from cache. Retry after the rate limit window passes.",
            flush=True,
        )


def _badge(score: float) -> str:
    """Return a compact badge for a numeric score."""
    for threshold, b in _SCORE_BADGES:
        if score >= threshold:
            return b
    return _DEFAULT_BADGE


def _cmd_output(args: argparse.Namespace) -> tuple:
    """Extract common output args from any cmd_* handler.

    Returns (output_dir, fmt).
    """
    global _JSON_OUTPUT_PATH
    output_dir = getattr(args, "output_dir", "reports")
    fmt = getattr(args, "format", "both")
    if getattr(args, "json", False):
        fmt = "json"
    out_path = str(getattr(args, "output", "") or "").strip()
    if out_path and _JSON_OUTPUT_PATH is None:
        _JSON_OUTPUT_PATH = out_path
    return (output_dir, fmt)


def _cmd_error(msg: str, show_traceback: bool = False) -> None:
    """Print error to stderr, optionally with traceback."""
    print(msg, file=sys.stderr)
    if show_traceback:
        import traceback

        traceback.print_exc(file=sys.stderr)


def _compact_json_summary(payload: Any) -> Dict[str, Any]:
    """Build a compact summary dict for --output file mode."""
    summary: Dict[str, Any] = {}
    if not isinstance(payload, dict):
        return summary
    for key in (
        "market",
        "preset",
        "status",
        "ok",
        "count",
        "total",
        "error_count",
        "warn_count",
        "table_count",
        "checks_run",
        "latest_date",
    ):
        if key in payload:
            summary[key] = payload[key]
    for list_key in ("candidates", "results", "issues", "symbols", "rows"):
        val = payload.get(list_key)
        if isinstance(val, list):
            summary[f"{list_key}_count"] = len(val)
    return summary


def _emit_json(payload: dict) -> None:
    """Write a minified JSON payload to stdout or --output file with summary."""
    global _JSON_OUTPUT_PATH
    target = _JSON_STDOUT if _JSON_STDOUT is not None else sys.stdout
    serialized = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), default=str
    )
    if _JSON_OUTPUT_PATH:
        out_file = Path(_JSON_OUTPUT_PATH)
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(serialized, encoding="utf-8")
        _JSON_OUTPUT_PATH = None
        envelope = {
            "output_path": str(out_file),
            "bytes": len(serialized.encode("utf-8")),
            "summary": _compact_json_summary(payload),
        }
        print(
            json.dumps(
                envelope, ensure_ascii=False, separators=(",", ":"), default=str
            ),
            file=target,
        )
        return
    print(serialized, file=target)


def _save_report(
    name: str,
    fmt: str,
    output_dir: str,
    data: Optional[dict] = None,
    md: Optional[str] = None,
    metadata: Optional[dict] = None,
) -> None:
    """Save reports, or stream minified JSON without touching disk in JSON mode.

    Args:
        name: Report name used for file output.
        fmt: Output format: ``json``, ``md``, ``both``, or ``none``.
        output_dir: Directory for file-based formats.
        data: Structured payload for JSON formats.
        md: Markdown text for Markdown formats.
        metadata: Optional report metadata for file-based JSON reports.
    """
    if fmt == "none":
        return
    if fmt == "json":
        if data is not None:
            _emit_json(data)
        return
    if fmt == "both" and data is not None:
        save_report(data, name, output_dir=output_dir, metadata=metadata)
    if fmt in ("md", "both") and md is not None:
        save_markdown(md, name, output_dir=output_dir)


def _emit_json_error(message: str) -> None:
    """Emit a JSON error payload when the caller requested JSON output."""
    _emit_json({"error": message})


def _fail_or_print(args: argparse.Namespace, message: str) -> None:
    """Report a command failure as JSON in JSON mode, otherwise to stderr."""
    if _is_json_mode(args):
        _emit_json_error(message)
    else:
        print(message, file=sys.stderr)


def _print_pool_summary(market: str) -> None:
    """Print a concise summary of a refreshed pool."""
    if market == "FUND":
        pool = get_etf_pool()
    else:
        pool = get_stock_pool(market)
    if not pool:
        print(f"  {market}: 0 entries (no data)")
        return
    total = len(pool)
    labels = sorted(r.get("updated_at", "") for r in pool if r.get("updated_at"))
    updated_at = labels[-1] if labels else "?"
    name = {
        "A": "A 股",
        "HK": "港股",
        "US": "美股",
        "FUND": "ETF",
    }.get(market, market)
    parts = [f"{total} 只"]
    if market != "FUND":
        dates = sorted(
            str(r.get("list_date", "")).strip()
            for r in pool
            if str(r.get("list_date", "")).strip()
        )
        if dates:
            parts.append(f"最早={dates[0]}, 最晚={dates[-1]}")
    print(f"  {name}: {', '.join(parts)} (updated={updated_at})")


def _safe_market_regime(market: str, cached_only: bool = False) -> dict:
    """Return a best-effort market regime analysis."""
    try:
        return analyze_market_regime(market, cached_only=cached_only)
    except Exception as exc:
        return {
            "market": market,
            "status": "error",
            "score": 50.0,
            "posture": "neutral",
            "posture_label": "中性",
            "risk_budget": 1.0,
            "new_positions_allowed": True,
            "reasons": [f"market_regime_error: {exc}"],
            "breadth": {},
            "technical": {},
        }
