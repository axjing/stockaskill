"""Validate the stockaskill SKILL.md structure and reference files.

Checks:
  - SKILL.md exists and has valid frontmatter
  - name == directory name
  - description is non-empty
  - All reference file paths exist
  - Scripts are importable or PEP 723-compatible
"""

# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///

import argparse
import re
import shlex
import sys
from pathlib import Path
from typing import Callable, List, Optional, Set, Tuple

from python_compat import require_supported_python

_PATH_CODE_PATTERN = re.compile(
    r"`((?:references|scripts|agents|assets)/[^`\s]+)`"
)
_NUMERIC_PLACEHOLDERS = {"N", "amount", "days", "limit", "top", "top-k"}

require_supported_python("stockaskill validation")


def _parse_frontmatter(text: str) -> Optional[dict]:
    m = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
    if not m:
        return None
    front = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            key, _, val = line.partition(":")
            front[key.strip()] = val.strip()
    return front


def _extract_reference_paths(text: str) -> Set[str]:
    """Extract local skill reference paths from markdown and inline code."""
    refs: Set[str] = set()
    for match in re.finditer(r"\[([^\]]+)\]\(([^)]+)\)", text):
        ref_path = match.group(2)
        if ref_path.startswith("http"):
            continue
        refs.add(ref_path)
    for match in re.finditer(r"\[\[([^\]]+)\]\]", text):
        refs.add(match.group(1))
    for match in _PATH_CODE_PATTERN.finditer(text):
        refs.add(match.group(1))
    return refs


def _join_continuations(text: str) -> List[str]:
    """Join shell backslash-continued lines into single logical lines."""
    logical: List[str] = []
    buf = ""
    for raw_line in text.splitlines():
        stripped = raw_line.rstrip()
        if stripped.endswith("\\"):
            buf += stripped[:-1] + " "
        else:
            if buf:
                logical.append(buf + raw_line.lstrip())
                buf = ""
            else:
                logical.append(raw_line)
    if buf:
        logical.append(buf)
    return logical


def _normalize_doc_cli_tokens(cmd_tail: str) -> List[str]:
    """Replace doc placeholders and optional brackets with parseable tokens."""
    cleaned = re.sub(r"\s+#.*$", "", cmd_tail).strip()
    # Unwrap optional bracket groups such as [--code <code>] or [--track]
    cleaned = re.sub(r"\[([^\]]+)\]", r"\1", cleaned)
    # Collapse nested or backtick wrapping
    cleaned = cleaned.strip("`").strip()

    def _sub_placeholder(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if "|" in inner:
            return inner.split("|", 1)[0].strip()
        if inner in _NUMERIC_PLACEHOLDERS or inner.endswith("_days"):
            return "10"
        return "600519"

    cleaned = re.sub(r"<([^>]+)>", _sub_placeholder, cleaned)
    try:
        return shlex.split(cleaned)
    except ValueError:
        return cleaned.split()


def extract_doc_cli_commands(text: str) -> List[Tuple[int, str, List[str]]]:
    """Extract documented ``run.py <args>`` invocations from markdown text.

    Args:
        text: Markdown document text.

    Returns:
        List of ``(line_number, raw_command, argv_tokens)`` tuples.
    """
    results: List[Tuple[int, str, List[str]]] = []
    pattern = re.compile(r'run\.py["\']?\s+(.+)$')
    for idx, line in enumerate(_join_continuations(text), start=1):
        match = pattern.search(line)
        if not match:
            continue
        tail = match.group(1).strip()
        # Ignore prose descriptions like "run.py ...", or python inline code
        if tail.startswith("...") or tail.endswith(";"):
            continue
        if "`" in tail and not tail.endswith("`"):
            tail = tail.split("`", 1)[0].strip()
        tokens = _normalize_doc_cli_tokens(tail)
        if tokens and not tokens[0].startswith("-"):
            results.append((idx, tail, tokens))
    return results


def validate_doc_cli_commands(doc_paths: List[Path]) -> List[str]:
    """Validate that documented ``run.py`` CLI commands parse under cli.py.

    Args:
        doc_paths: Markdown files to scan for ``run.py`` examples.

    Returns:
        List of error messages for any unparseable command examples.
    """
    import cli

    def _noop(*_args: object, **_kwargs: object) -> None:
        pass

    handler_names = (
        "cmd_route",
        "cmd_workflow",
        "cmd_scorecard",
        "cmd_thesis",
        "cmd_theme_scan",
        "cmd_diagnose",
        "cmd_screen",
        "cmd_portfolio",
        "cmd_market_regime",
        "cmd_risk_alert",
        "cmd_fetch",
        "cmd_sync",
        "cmd_status",
        "cmd_backtest",
        "cmd_scheduler",
        "cmd_cache",
        "cmd_track",
    )
    handlers: dict[str, Callable[..., None]] = {name: _noop for name in handler_names}
    parser = cli.build_parser(**handlers)

    errors: List[str] = []
    for path in doc_paths:
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        for line_no, raw_cmd, tokens in extract_doc_cli_commands(text):
            try:
                parser.parse_args(tokens)
            except SystemExit:
                errors.append(
                    f"{path.name}:{line_no}: invalid documented CLI command: {raw_cmd}"
                )
    return errors


def validate(skill_dir: str = ".") -> List[str]:
    errors: List[str] = []
    root = Path(skill_dir).resolve()
    skill_md = root / "SKILL.md"

    # Check SKILL.md
    if not skill_md.exists():
        errors.append(f"SKILL.md not found in {root}")
        return errors

    text = skill_md.read_text(encoding="utf-8")
    front = _parse_frontmatter(text)
    if front is None:
        errors.append(
            "SKILL.md: missing or invalid YAML frontmatter "
            "(must start with ---)"
        )
    else:
        name = front.get("name", "")
        if not name:
            errors.append("SKILL.md: frontmatter 'name' is empty")
        elif name != root.name:
            errors.append(f"SKILL.md: name '{name}' != directory name '{root.name}'")

        if not front.get("description", ""):
            errors.append("SKILL.md: frontmatter 'description' is empty")

    # Check reference file paths ([[ref]] or [text](path) patterns)
    for ref in sorted(_extract_reference_paths(text)):
        ref_file = root / ref
        if not ref_file.exists():
            errors.append(f"Reference not found: {ref}")

    # Check scripts directory
    scripts_dir = root / "scripts"
    if scripts_dir.exists():
        for py_file in sorted(scripts_dir.glob("*.py")):
            if py_file.name == "__init__.py":
                continue
            try:
                compile(py_file.read_text(encoding="utf-8"), py_file.name, "exec")
            except SyntaxError as e:
                errors.append(f"Script syntax error: {py_file.name} — {e}")

    return errors


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate stockaskill structure")
    parser.add_argument(
        "dir",
        nargs="?",
        default=".",
        help="Skill directory or '-' for stdin",
    )
    args = parser.parse_args()

    skill_dir = args.dir
    if skill_dir == "-":
        text = sys.stdin.read()
        front = _parse_frontmatter(text)
        if front is None:
            print("FAIL: invalid or missing frontmatter (stdin)")
            sys.exit(1)
        print(
            "PASS (stdin):"
            f" name={front.get('name', '?')},"
            f" description={front.get('description', '?')}"
        )
        return

    errors = validate(skill_dir)
    if errors:
        print(f"FAIL ({len(errors)} issue(s)):")
        for e in errors:
            print(f"  - {e}")
        sys.exit(1)
    else:
        print("PASS: all validation checks OK")


if __name__ == "__main__":
    main()
