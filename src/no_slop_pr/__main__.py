"""Allow running the CLI via `python3 -m no_slop_pr`."""

from __future__ import annotations

from no_slop_pr.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
