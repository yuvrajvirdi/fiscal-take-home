"""stage 1: hit each company's IR site, classify what we find, download the
annual reports. writes data/manifests/<slug>.json.

    python scripts/01_scrape.py                # all companies
    python scripts/01_scrape.py asml novo-nordisk
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.companies import COMPANIES, get_company  # noqa: E402
from src.scraper import scrape_company  # noqa: E402


def main(argv: list[str]) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    if argv:
        companies = [get_company(s) for s in argv]
    else:
        companies = list(COMPANIES)
    for c in companies:
        recs = scrape_company(c)
        ar = [r for r in recs if r.doc_type == "annual_report"]
        print(f"\n=== {c.name} ({c.slug}) ===")
        print(f"  total PDFs   : {len(recs)}")
        print(f"  annual reports: {len(ar)}  years={sorted({r.fiscal_year for r in ar if r.fiscal_year})}")
        from collections import Counter
        types = Counter(r.doc_type for r in recs)
        for k, v in types.most_common():
            print(f"    {k:25s} {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
