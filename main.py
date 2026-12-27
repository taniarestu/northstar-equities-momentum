#!/usr/bin/env python3
"""Sandbox entrypoint for the predicted-stocks-week-01 entry.

Copies PREDICTED.json (the bind-by-receipt file) into the output
directory. In the make.fun sandbox the source lives at
/bot/PREDICTED.json and the destination is /output/PREDICTED.json.
For local testing, MAKEFUN_OUTPUT_DIR overrides the destination
directory and a PREDICTED.json sitting next to this file is used
when /bot/PREDICTED.json is absent.

The copy is byte-for-byte, so repeated runs produce byte-identical
output. The output directory is created if needed and is never
deleted (it may be a mount point in the grader container).
"""

import os
import sys
from pathlib import Path


def source_path() -> Path:
    bot_copy = Path("/bot/PREDICTED.json")
    if bot_copy.is_file():
        return bot_copy
    return Path(__file__).resolve().parent / "PREDICTED.json"


def output_dir() -> Path:
    override = os.environ.get("MAKEFUN_OUTPUT_DIR")
    if override:
        return Path(override)
    return Path("/output")


def main() -> int:
    src = source_path()
    if not src.is_file():
        print(f"PREDICTED.json not found at {src}", file=sys.stderr)
        return 1
    dest_dir = output_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "PREDICTED.json"
    # Read the source once and write it back unchanged. Writing to a
    # sibling temp file first, then renaming over the destination,
    # means a reader never sees a half-written PREDICTED.json and a
    # second run replaces the first run's file with identical bytes.
    payload = src.read_bytes()
    tmp = dest_dir / ".PREDICTED.json.tmp"
    with open(tmp, "wb") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, dest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
