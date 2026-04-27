"""scrape ir pages, classify pdfs, download the annual reports.

flow:
    discover()        -> [PDFRecord]   just url + where we found it
    classify()        -> sets doc_type + fiscal_year
    download()        -> writes pdf to disk, fills sha1/bytes/local_path
    write_manifest()  -> data/manifests/<slug>.json

doc_types we care about: annual_report, form_20f, half_year_report,
quarterly_report, investor_presentation, earnings_release,
corporate_governance, remuneration_report, sustainability_report,
tax_report, financial_workbook, other.

only annual_report flows to the llm; the rest stay in the manifest so the
"all filings scraped/classified" deliverable is covered.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable, List, Optional, Set
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from .companies import Company
from .paths import MANIFEST_DIR, PDF_DIR

log = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
REQ_TIMEOUT = 60

# schneider's cdn (and a few others) 403 a bare python ua. send the full
# chrome header set so we look enough like a real browser.
_BROWSER_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Sec-Ch-Ua": '"Chromium";v="126", "Not(A:Brand";v="24"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"macOS"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}


# ---- record ----
@dataclass
class PDFRecord:
    company_slug: str
    url: str
    source_page: str = ""        # where we discovered it
    title: str = ""              # link text if any
    filename: str = ""           # decoded last path segment
    doc_type: str = "unknown"
    fiscal_year: Optional[int] = None
    bytes: Optional[int] = None
    sha1: Optional[str] = None
    local_path: Optional[str] = None
    classification_reason: str = ""

    def to_json(self) -> dict:
        return asdict(self)


# ---- discovery ----
def _new_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(_BROWSER_HEADERS)
    return s


def _normalise_pdf_url(raw: str) -> str:
    # drop tracking params, keep host + path
    p = urlparse(raw)
    return f"{p.scheme}://{p.netloc}{p.path}"


def _scrape_page(session: requests.Session, url: str) -> List[tuple[str, str]]:
    try:
        r = session.get(url, timeout=REQ_TIMEOUT)
        r.raise_for_status()
    except requests.RequestException as e:
        log.warning("fetch failed: %s -- %s", url, e)
        return []
    soup = BeautifulSoup(r.text, "lxml")
    out: List[tuple[str, str]] = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if ".pdf" not in href.lower():
            continue
        absolute = urljoin(url, href)
        if ".pdf" not in urlparse(absolute).path.lower():
            continue
        text = " ".join(a.get_text(" ", strip=True).split())
        out.append((absolute, text))
    # some sites stick pdf urls in json blobs / data-* attrs. cheap regex sweep.
    for m in re.finditer(r"https?://[^\s\"'<>]+\.pdf", r.text, re.IGNORECASE):
        out.append((m.group(0), ""))
    return out


def discover(company: Company) -> List[PDFRecord]:
    session = _new_session()
    seen: Set[str] = set()
    records: List[PDFRecord] = []

    for seed in company.seed_urls:
        log.info("[%s] crawling seed %s", company.slug, seed)
        for raw_url, text in _scrape_page(session, seed):
            url = _normalise_pdf_url(raw_url)
            if url in seen:
                continue
            seen.add(url)
            filename = unquote(Path(urlparse(url).path).name)
            records.append(
                PDFRecord(
                    company_slug=company.slug,
                    url=url,
                    source_page=seed,
                    title=text,
                    filename=filename,
                )
            )

    # toss in our curated direct pdf urls (stuff that's not in any static html)
    for url in company.known_pdf_urls:
        n = _normalise_pdf_url(url)
        if n in seen:
            continue
        seen.add(n)
        filename = unquote(Path(urlparse(n).path).name)
        records.append(
            PDFRecord(
                company_slug=company.slug,
                url=n,
                source_page="(curated)",
                title="",
                filename=filename,
            )
        )

    log.info("[%s] discovered %d unique PDFs", company.slug, len(records))
    return records


# ---- classification ----
# first-match wins. high priority block first, then less-specific stuff,
# then a catch-all "annual report" pattern at the bottom.
_RULES: list[tuple[str, str, str]] = [
    # unambiguous markers - must be annual_report, no question
    # asml 2017-19 used "Integrated Report based on US GAAP"; 2020+ used "Annual Report"
    ("annual_report",        r"(integrated|annual)[-_\s]*report[-_\s]*based[-_\s]*on[-_\s]*(us[-_\s]*gaap|ifrs|usgaap)", "filename"),
    # french URD / older "Registration Document" - also unambiguous
    ("annual_report",        r"\b(universal[-_\s]*registration[-_\s]*document|registration[-_\s]*document)\b", "filename"),
    # esg supplements - definitely NOT the annual report
    ("sustainability_report",r"\b(gri[-_\s]*content|tcfd|cdp[-_\s]*report|climate[-_\s]*related|csrd[-_\s]*report)\b", "filename"),
    ("tax_report",           r"\b(tax[-_\s]*report|country[-_\s]*by[-_\s]*country|cbcr)\b", "filename"),
    # mid - clearly not the annual report
    ("form_20f",             r"\b(form[-_\s]*20[-_\s]*f|20-?f)\b",                    "filename"),
    ("half_year_report",     r"\b(statutor(?:y)?[-_\s]*interim|half[-_\s]*year|h1[-_\s]*report|interim[-_\s]*report)\b", "filename"),
    ("quarterly_report",     r"\b(q[1-4][-_\s]*\d{4}|quarterly|quarter[-_\s]*\d|3[-_\s]*month|6[-_\s]*month|9[-_\s]*month)\b", "filename"),
    ("earnings_release",     r"\b(company[-_\s]*announcement|press[-_\s]*release|earnings|results[-_\s]*announcement)\b", "filename"),
    ("investor_presentation",r"\b(investor[-_\s]*presentation|presentation|capital[-_\s]*markets|cmd|roadshow|fact[-_\s]*sheet)\b", "filename"),
    ("financial_workbook",   r"\b(financial[-_\s]*workbook|financial[-_\s]*data|financial[-_\s]*model)\b", "filename"),
    ("corporate_governance", r"\b(corporate[-_\s]*governance|governance[-_\s]*report|articles[-_\s]*of[-_\s]*association|by[-_\s]*laws)\b", "filename"),
    ("remuneration_report",  r"\b(remuneration|compensation[-_\s]*report)\b",          "filename"),
    # bare "integrated report" w/o a gaap/ifrs qualifier = esg report (most issuers do this)
    ("sustainability_report",r"\b(sustainab|esg[-_\s]*report|csr[-_\s]*report|integrated[-_\s]*report|csrd)\b", "filename"),
    # catch-all
    ("annual_report",        r"\b(annual[-_\s]*report|nn[-_\s]*ar\d{2}|us[-_\s]*gaap|ifrs)\b", "filename"),
    ("annual_report",        r"\b(annual[-_\s]*report|registration[-_\s]*document|universal[-_\s]*registration|form[-_\s]*20[-_\s]*f)\b", "title"),
]
# fallback: still "unknown" but has both a 4-digit year and "annual"-ish word
_FALLBACK = re.compile(
    r"(annual|registration|integrated|us[-_\s]*gaap|ifrs).*\b(19|20)\d{2}\b|"
    r"\b(19|20)\d{2}\b.*(annual|registration|integrated|us[-_\s]*gaap|ifrs)",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")


def _classify_text(text: str) -> tuple[str, str]:
    t = text.lower().replace("%20", " ").replace("_", "-")
    for doc_type, pattern, _bucket in _RULES:
        if re.search(pattern, t, re.IGNORECASE):
            return doc_type, f"matched /{pattern}/"
    if _FALLBACK.search(t):
        return "annual_report", "matched fallback (annual/registration + year)"
    return "other", "no rule matched"


def _years_in(text: str) -> List[int]:
    return [int(m.group(0)) for m in _YEAR_RE.finditer(text)]


def _infer_fiscal_year(rec: PDFRecord) -> Optional[int]:
    candidates = _years_in(rec.filename) + _years_in(rec.title)
    candidates = [y for y in candidates if 1995 <= y <= 2030]
    if not candidates:
        return None
    # multiple years in path? prefer the year token from the *filename* (last
    # one wins). e.g. "annual_report/2025/novo-nordisk-annual-report-2024.pdf"
    # -> we want 2024 (the report year), not 2025 (the filing folder).
    fname_years = [y for y in _years_in(rec.filename) if 1995 <= y <= 2030]
    if fname_years:
        return fname_years[-1]
    return min(candidates)


def classify(records: Iterable[PDFRecord]) -> None:
    for rec in records:
        # filename first, fall back to link text
        doc_type, reason = _classify_text(rec.filename)
        if doc_type in ("other", "unknown") and rec.title:
            doc_type, reason = _classify_text(rec.title)
        rec.doc_type = doc_type
        rec.classification_reason = reason
        rec.fiscal_year = _infer_fiscal_year(rec)


# ---- download ----
def _safe_filename(rec: PDFRecord) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", rec.filename) or "report.pdf"
    if not base.lower().endswith(".pdf"):
        base += ".pdf"
    return base


def download(rec: PDFRecord, *, session: Optional[requests.Session] = None,
             skip_existing: bool = True, retries: int = 3) -> None:
    session = session or _new_session()
    target_dir = PDF_DIR / rec.company_slug
    target_dir.mkdir(parents=True, exist_ok=True)

    fn = _safe_filename(rec)
    if rec.fiscal_year and not fn.startswith(str(rec.fiscal_year)):
        fn = f"{rec.fiscal_year}_{fn}"
    if rec.doc_type and rec.doc_type != "annual_report":
        fn = f"{rec.doc_type}__{fn}"
    target = target_dir / fn

    # already on disk + non-trivial size? skip the network hit
    if skip_existing and target.exists() and target.stat().st_size > 50_000:
        rec.local_path = str(target.relative_to(PDF_DIR.parent))
        rec.bytes = target.stat().st_size
        rec.sha1 = _sha1_file(target)
        return

    last_exc: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            with session.get(rec.url, timeout=REQ_TIMEOUT, stream=True) as r:
                r.raise_for_status()
                tmp = target.with_suffix(".pdf.part")
                hasher = hashlib.sha1()
                size = 0
                with open(tmp, "wb") as fh:
                    for chunk in r.iter_content(chunk_size=64 * 1024):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        hasher.update(chunk)
                        size += len(chunk)
                tmp.replace(target)
            rec.local_path = str(target.relative_to(PDF_DIR.parent))
            rec.bytes = size
            rec.sha1 = hasher.hexdigest()
            return
        except requests.RequestException as e:
            last_exc = e
            log.warning("download attempt %d/%d failed for %s: %s",
                        attempt, retries, rec.url, e)
            time.sleep(1.5 * attempt)
    log.error("giving up on %s -- %s", rec.url, last_exc)


def _sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(64 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# ---- manifest ----
def write_manifest(company: Company, records: List[PDFRecord]) -> Path:
    out = MANIFEST_DIR / f"{company.slug}.json"
    payload = {
        "company": {
            "slug": company.slug,
            "name": company.name,
            "ticker": company.ticker,
            "exchange": company.exchange,
            "country": company.country,
            "currency": company.currency,
            "fiscal_year_end": company.fiscal_year_end,
            "ir_url": company.ir_url,
        },
        "pdfs": [r.to_json() for r in records],
        "summary_by_doc_type": _summary_by_type(records),
    }
    out.write_text(json.dumps(payload, indent=2))
    return out


def _summary_by_type(records: List[PDFRecord]) -> dict:
    out: dict[str, int] = {}
    for r in records:
        out[r.doc_type] = out.get(r.doc_type, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


# ---- glue ----
def scrape_company(company: Company, *, download_only: Optional[set[str]] = None) -> List[PDFRecord]:
    download_only = download_only or {"annual_report"}
    records = discover(company)
    classify(records)

    # asml's per-year archive page lists US-GAAP + IFRS + statutory all as
    # annual_report. keep one canonical version per year.
    records = _prefer_canonical_annual(records, company.slug)

    session = _new_session()
    for rec in records:
        if rec.doc_type in download_only and rec.fiscal_year:
            log.info("[%s] downloading %s (%s)", company.slug, rec.filename, rec.fiscal_year)
            download(rec, session=session)
    write_manifest(company, records)
    return records


def _prefer_canonical_annual(records: List[PDFRecord], slug: str) -> List[PDFRecord]:
    grouped: dict[tuple[str, int], List[PDFRecord]] = {}
    others: List[PDFRecord] = []
    for r in records:
        if r.doc_type == "annual_report" and r.fiscal_year:
            grouped.setdefault((r.doc_type, r.fiscal_year), []).append(r)
        else:
            others.append(r)

    kept: List[PDFRecord] = list(others)
    for (_doc, _yr), group in grouped.items():
        kept.append(_pick_one(group, slug))
    # sort: annual reports first (newest year first), then everything else
    kept.sort(key=lambda r: (
        0 if r.doc_type == "annual_report" else 1,
        -(r.fiscal_year or 0),
        r.doc_type,
        r.filename,
    ))
    return kept


def _pick_one(group: List[PDFRecord], slug: str) -> PDFRecord:
    # tiebreaker when the same year has multiple AR variants
    def score(r: PDFRecord) -> int:
        f = r.filename.lower()
        s = 0
        if slug == "asml":
            # us-gaap > ifrs > statutory > 20-F
            if "us-gaap" in f or "us_gaap" in f or "us gaap" in f:
                s += 100
            if "ifrs" in f:
                s += 50
            if "statutory" in f:
                s += 25
            if "20-f" in f or "20f" in f:
                s += 10
        elif slug == "novo-nordisk":
            # integrated AR over the 20-F
            if "annual-report" in f or "annual report" in f or "nn-ar" in f:
                s += 100
            if "20-f" in f or "20f" in f:
                s -= 50
        else:
            if "universal-registration" in f or "registration-document" in f or "annual-report" in f:
                s += 100
        return s
    group.sort(key=score, reverse=True)
    return group[0]
