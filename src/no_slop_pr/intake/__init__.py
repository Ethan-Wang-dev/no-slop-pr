"""Safe dual intake package (`--brief` and `--issue`) and untrusted text sanitization (Layer 1)."""

from __future__ import annotations

from no_slop_pr.intake.brief import load_brief_file
from no_slop_pr.intake.github import (
    MAINTAINER_ASSOCIATIONS,
    fetch_github_issue,
    parse_github_issue_url,
    read_repo_contracts,
)
from no_slop_pr.intake.sanitize import sanitize_untrusted_text, wrap_untrusted_block

__all__ = [
    "MAINTAINER_ASSOCIATIONS",
    "fetch_github_issue",
    "load_brief_file",
    "parse_github_issue_url",
    "read_repo_contracts",
    "sanitize_untrusted_text",
    "wrap_untrusted_block",
]
