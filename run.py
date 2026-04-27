"""runs the whole thing: scrape -> extract -> compile.

    python run.py                                  # all 3 companies
    python run.py --slug asml                      # just one
    python run.py --model gpt-5.5-mini --workers 12

if you wanna tweak a single stage, just call the matching scripts/0X_*.py
directly - this is just a wrapper that calls them in order.
"""
from __future__ import annotations

import argparse
import logging
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCRIPTS = ROOT / "scripts"


def _sh(stage: str, extra: list[str]) -> None:
    cmd = [sys.executable, str(SCRIPTS / stage), *extra]
    logging.info("$ %s", " ".join(cmd))
    subprocess.check_call(cmd)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--slug", action="append", default=None, help="company slug(s) to run; default = all")
    ap.add_argument("--periods", type=int, default=10, help="how many cols in the final tables")
    ap.add_argument("--model", default=None, help="override OPENAI_MODEL for the extraction stage")
    ap.add_argument("--workers", type=int, default=8, help="parallel api calls during extraction")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    # 01_scrape takes positional slugs; 02/03 take --slug. mildly annoying but eh.
    scrape_args = list(args.slug) if args.slug else []

    extract_args = ["--workers", str(args.workers)]
    if args.model:
        extract_args += ["--model", args.model]
    for s in args.slug or []:
        extract_args += ["--slug", s]

    compile_args = ["--periods", str(args.periods)]
    for s in args.slug or []:
        compile_args += ["--slug", s]

    _sh("01_scrape.py", scrape_args)
    _sh("02_extract.py", extract_args)
    _sh("03_compile.py", compile_args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
