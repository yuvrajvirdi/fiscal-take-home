"""stage 2: for each annual-report pdf, locate the IS/BS/CF pages and extract
them via openai. writes data/extracted/<slug>/<year>__<statement>.json.

    python scripts/02_extract.py                          # all companies
    python scripts/02_extract.py --slug asml              # one company
    python scripts/02_extract.py --slug asml --year 2024  # one report
    python scripts/02_extract.py --force                  # re-run even if cached
    python scripts/02_extract.py --workers 12             # parallel api calls
    python scripts/02_extract.py --model gpt-5.5-mini     # cheaper model
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.companies import COMPANIES, get_company  # noqa: E402
from src.llm_extractor import extract_statement, DEFAULT_MODEL  # noqa: E402
from src.paths import MANIFEST_DIR, PDF_DIR  # noqa: E402
from src.pdf_locator import locate_with_toc_hint, STATEMENTS, StatementPages  # noqa: E402


@dataclass
class Job:
    company_slug: str
    company_name: str
    fiscal_year: int
    pdf_path: Path
    statement: str
    pages: StatementPages


def _run_one(job: Job, *, model: str, force: bool) -> tuple[Job, str]:
    try:
        extract_statement(
            job.pages,
            company_slug=job.company_slug,
            company_name=job.company_name,
            fiscal_year=job.fiscal_year,
            source_pdf=job.pdf_path,
            model=model,
            skip_if_cached=not force,
        )
        return job, f"ok ({job.pages.start_page}-{job.pages.end_page})"
    except Exception as e:
        logging.exception("[%s %d] extract %s failed: %s",
                          job.company_slug, job.fiscal_year, job.statement, e)
        return job, f"error: {e}"


def main() -> int:
    load_dotenv(override=True)
    ap = argparse.ArgumentParser()
    ap.add_argument("--slug", action="append", default=None)
    ap.add_argument("--year", type=int, default=None)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--workers", type=int, default=8, help="parallel api calls (1 = serial)")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    companies = (
        [get_company(s) for s in args.slug] if args.slug else list(COMPANIES)
    )

    # phase 1: locate the statement pages for every report (sequential, fast)
    jobs: list[Job] = []
    no_pages: list[tuple[str, int, str]] = []
    for company in companies:
        manifest_path = MANIFEST_DIR / f"{company.slug}.json"
        if not manifest_path.exists():
            logging.warning("no manifest for %s; run scripts/01_scrape.py first", company.slug)
            continue
        manifest = json.loads(manifest_path.read_text())
        annual = [r for r in manifest["pdfs"]
                  if r.get("doc_type") == "annual_report"
                  and r.get("local_path")
                  and r.get("fiscal_year")]
        if args.year:
            annual = [r for r in annual if r["fiscal_year"] == args.year]
        annual.sort(key=lambda r: r["fiscal_year"])
        for rec in annual:
            year = rec["fiscal_year"]
            pdf_path = PDF_DIR.parent / rec["local_path"]
            logging.info("locating statements: %s %d  %s", company.slug, year, pdf_path.name)
            try:
                located = locate_with_toc_hint(pdf_path)
            except Exception as e:
                logging.exception("locator failed: %s", e)
                continue
            for stmt in STATEMENTS:
                if stmt not in located:
                    no_pages.append((company.slug, year, stmt))
                    continue
                jobs.append(Job(
                    company_slug=company.slug,
                    company_name=company.name,
                    fiscal_year=year,
                    pdf_path=pdf_path,
                    statement=stmt,
                    pages=located[stmt],
                ))

    logging.info("%d extraction jobs queued (%d pages-not-located).", len(jobs), len(no_pages))

    # phase 2: fan the api calls out across a thread pool
    statuses: dict[tuple[str, int, str], str] = {}
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        futures = [ex.submit(_run_one, j, model=args.model, force=args.force) for j in jobs]
        done = 0
        for fut in as_completed(futures):
            job, status = fut.result()
            statuses[(job.company_slug, job.fiscal_year, job.statement)] = status
            done += 1
            logging.info("[%d/%d] %s %d %s -> %s",
                         done, len(jobs), job.company_slug, job.fiscal_year, job.statement, status)
    for tup in no_pages:
        statuses[tup] = "no-pages-located"

    print("\n\n=== Extraction summary ===")
    for slug in sorted({k[0] for k in statuses}):
        print(f"\n{slug}:")
        years_for_slug = sorted({k[1] for k in statuses if k[0] == slug})
        for y in years_for_slug:
            inc = statuses.get((slug, y, "income_statement"), "-")[:14]
            bs  = statuses.get((slug, y, "balance_sheet"),    "-")[:14]
            cf  = statuses.get((slug, y, "cash_flow_statement"), "-")[:14]
            print(f"  {y}: IS={inc:14s}  BS={bs:14s}  CF={cf:14s}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
