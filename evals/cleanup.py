"""List or remove evaluation run folders older than a chosen retention period."""
from __future__ import annotations

import argparse
import os
import shutil
import time
from pathlib import Path

RESULTS_ROOT = Path(__file__).resolve().parent / "results"


def _assert_no_reparse_points(root: Path) -> None:
    for current, dirs, files in os.walk(root, followlinks=False):
        for name in [*dirs, *files]:
            path = Path(current) / name
            stat = path.lstat()
            if path.is_symlink() or getattr(stat, "st_file_attributes", 0) & 0x400:
                raise ValueError(f"refusing to clean a run containing a reparse point: {path}")


def cleanup(max_age_days: int = 30, *, delete: bool = False) -> list[Path]:
    if max_age_days < 1:
        raise ValueError("max_age_days must be at least 1")
    if RESULTS_ROOT.is_symlink():
        raise ValueError(f"refusing to use a symlink as the results root: {RESULTS_ROOT}")
    root = RESULTS_ROOT.resolve()
    expected_parent = Path(__file__).resolve().parent
    if root.parent != expected_parent:
        raise ValueError(f"refusing to clean outside the evals directory: {root}")
    if not root.exists():
        return []
    cutoff = time.time() - max_age_days * 24 * 60 * 60
    expired = []
    for candidate in root.iterdir():
        if candidate.is_symlink() or not candidate.is_dir() or candidate.stat().st_mtime >= cutoff:
            continue
        resolved = candidate.resolve(strict=True)
        if resolved.parent != root:
            raise ValueError(f"refusing to remove path outside results root: {candidate}")
        expired.append(candidate)
    if delete:
        for candidate in expired:
            _assert_no_reparse_points(candidate)
            shutil.rmtree(candidate)
    return expired


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-age-days", type=int, default=30)
    parser.add_argument("--delete", action="store_true", help="remove the listed run directories")
    args = parser.parse_args()
    expired = cleanup(args.max_age_days, delete=args.delete)
    action = "Removed" if args.delete else "Would remove"
    for path in expired:
        print(f"{action}: {path}")
    if not expired:
        print("No expired evaluation runs.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
