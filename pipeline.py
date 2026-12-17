#!/usr/bin/env python3
"""Ridgeline Quote Desk - pipeline runner.

For every RFQ file in rfqs/:
    1. check the file itself is usable (exists, is a file, is not empty)
    2. extraction.extract_rfq(path)  -> partial result
    3. matching.match_rfq(partial)   -> final result
    4. write outputs/<file stem>.json

A failure in one RFQ is logged and the run moves on to the next one. A failed
RFQ never writes (or overwrites) its output file.

Usage:
    python pipeline.py                        # every file in rfqs/
    python pipeline.py --only rfq_01_email    # selected RFQs (file stem or file name)

Exit code: 0 when every RFQ was written, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
from pathlib import Path

import extraction
import matching

ROOT = Path(__file__).resolve().parent
RFQ_DIR = ROOT / "rfqs"
OUT_DIR = ROOT / "outputs"

log = logging.getLogger("pipeline")


def find_rfqs(rfq_dir: Path, only: list[str] | None = None) -> list[Path]:
    """RFQ files in `rfq_dir`, sorted by name. Hidden files (.DS_Store...) are ignored."""
    if not rfq_dir.is_dir():
        raise SystemExit(f"RFQ directory not found: {rfq_dir}")

    files = sorted(p for p in rfq_dir.iterdir() if not p.name.startswith("."))
    if only:
        unknown = set(only) - {p.stem for p in files} - {p.name for p in files}
        if unknown:
            raise SystemExit(f"--only: no such RFQ: {', '.join(sorted(unknown))}")
        files = [p for p in files if p.stem in only or p.name in only]
    return files


def validate_file(path: Path) -> None:
    """Raise ValueError when the file cannot possibly be an RFQ."""
    if not path.is_file():
        raise ValueError("not a regular file")
    if not os.access(path, os.R_OK):
        raise ValueError("file is not readable")
    if path.stat().st_size == 0:
        raise ValueError("file is empty")


def write_json(path: Path, data) -> None:
    """Write through a temp file and rename, so a crash never leaves a half-written output."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def run(rfq_dir: Path = RFQ_DIR, out_dir: Path = OUT_DIR, only: list[str] | None = None) -> int:
    files = find_rfqs(rfq_dir, only)
    if not files:
        log.error("no RFQ files found in %s", rfq_dir)
        return 1

    failed = []
    for path in files:
        try:
            validate_file(path)
            partial = extraction.extract_rfq(path)
            result = matching.match_rfq(partial)
            write_json(out_dir / f"{path.stem}.json", result)
        except Exception as exc:  # one bad RFQ must not stop the others
            log.error("%s FAILED: %s: %s", path.name, type(exc).__name__, exc)
            failed.append(path.name)
        else:
            log.info("%s ok", path.name)

    log.info("done: %d ok, %d failed", len(files) - len(failed), len(failed))
    if failed:
        log.error("failed: %s", ", ".join(failed))
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Turn RFQ files into matched line items.")
    parser.add_argument("--only", nargs="+", metavar="RFQ", help="process only these RFQs (file stem or file name)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    return run(only=args.only)


if __name__ == "__main__":
    sys.exit(main())
