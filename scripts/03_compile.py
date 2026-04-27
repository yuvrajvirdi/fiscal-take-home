"""stage 3: merge per-report extractions into the final 10y tables.

    python scripts/03_compile.py                  # all companies
    python scripts/03_compile.py --slug asml      # one company
    python scripts/03_compile.py --periods 15     # show more columns
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.companies import COMPANIES, get_company  # noqa: E402
from src.compiler import compile_statement, load_extractions  # noqa: E402
from src.exporter import export_all  # noqa: E402
from src.pdf_locator import STATEMENTS  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--slug", action="append", default=None)
    ap.add_argument("--periods", type=int, default=10)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    companies = [get_company(s) for s in args.slug] if args.slug else list(COMPANIES)

    summary: list[tuple[str, str, int, int, list[str]]] = []
    for c in companies:
        for stmt in STATEMENTS:
            extr = load_extractions(c.slug, stmt)
            if not extr:
                logging.warning("[%s] no extractions for %s; skipping", c.slug, stmt)
                continue
            cs = compile_statement(c.slug, stmt, extractions=extr)
            paths = export_all(cs, n_periods=args.periods)
            n_periods_kept = min(args.periods, len(cs.periods))
            summary.append((c.slug, stmt, len(cs.rows), n_periods_kept, list(paths.values())))

    print("\n=== Compilation summary ===")
    for slug, stmt, n_rows, n_p, paths in summary:
        print(f"\n{slug} / {stmt}: {n_rows} line items x {n_p} periods")
        for p in paths:
            print(f"   - {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
