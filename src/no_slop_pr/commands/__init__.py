"""Uniform CLI subcommand handlers (Layer 2)."""

from __future__ import annotations

from no_slop_pr.commands.gate import run_check_command, run_verify_command
from no_slop_pr.commands.init import run_init_command
from no_slop_pr.commands.review import run_review_command
from no_slop_pr.commands.triage import run_triage_command

__all__ = [
    "run_check_command",
    "run_init_command",
    "run_review_command",
    "run_triage_command",
    "run_verify_command",
]
