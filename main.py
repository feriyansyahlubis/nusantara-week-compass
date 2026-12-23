#!/usr/bin/env python3
"""Entrypoint: copy PREDICTED.json to /output/PREDICTED.json byte-identically.

Runs in the grader sandbox with no network and no secrets. Creates the
output directory if needed (without removing anything); if /output cannot
be written, falls back to ./output next to the working directory.
"""

import shutil
import sys
from pathlib import Path


def main() -> int:
    source = Path(__file__).resolve().parent / "PREDICTED.json"
    if not source.exists():
        print(f"PREDICTED.json not found at {source}", file=sys.stderr)
        return 1
    for target_dir in (Path("/output"), Path.cwd() / "output"):
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target_dir / "PREDICTED.json")
            print(f"copied {source} -> {target_dir / 'PREDICTED.json'}")
            return 0
        except OSError as exc:
            print(f"cannot write to {target_dir}: {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
