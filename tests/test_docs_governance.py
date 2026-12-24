"""Documentation and skill-contract governance tests."""

from pathlib import Path

import validate_skill


def test_stockaskill_skill_structure_is_valid() -> None:
    """skills/stockaskill/SKILL.md passes frontmatter and reference checks."""
    repo_root = Path(__file__).resolve().parent.parent
    errors = validate_skill.validate(str(repo_root / "skills" / "stockaskill"))
    assert errors == []


def test_documented_cli_commands_parse() -> None:
    """Every run.py command example in SKILL.md, README.md, and AGENTS.md parses."""
    repo_root = Path(__file__).resolve().parent.parent
    docs = [
        repo_root / "skills" / "stockaskill" / "SKILL.md",
        repo_root / "README.md",
        repo_root / "AGENTS.md",
    ]
    errors = validate_skill.validate_doc_cli_commands(docs)
    assert errors == []


def test_validate_doc_cli_commands_rejects_unknown_flag(tmp_path: Path) -> None:
    """Broken CLI examples in markdown are caught by validate_doc_cli_commands."""
    bad_doc = tmp_path / "BAD.md"
    bad_doc.write_text(
        "```bash\n"
        "uv run python skills/stockaskill/scripts/run.py nonexistent-cmd --bad\n"
        "```\n",
        encoding="utf-8",
    )
    errors = validate_skill.validate_doc_cli_commands([bad_doc])
    assert len(errors) == 1
    assert "nonexistent-cmd" in errors[0]
