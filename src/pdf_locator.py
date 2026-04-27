"""find the IS / BS / CF pages inside an annual report.

how it works (kept dumb on purpose so it works across IFRS, US-GAAP, URDs):
    1. forward-scan pages w/ pdfplumber, skip the first 20% (boilerplate)
    2. on each page, look for a known header phrase + confirm there's an
       actual table (currency + 2 year columns) right below it
    3. once found, walk forward a few pages but stop if we hit the next
       statement or the notes section

we don't call the llm here. just text scan + page-range capture.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pdfplumber

log = logging.getLogger(__name__)


INCOME_STATEMENT = "income_statement"
BALANCE_SHEET    = "balance_sheet"
CASH_FLOW        = "cash_flow_statement"
STATEMENTS       = (INCOME_STATEMENT, BALANCE_SHEET, CASH_FLOW)


# header phrases that mean "this page starts the statement". match is
# case-insensitive and runs against every line on the page.
HEADER_PATTERNS: Dict[str, List[str]] = {
    INCOME_STATEMENT: [
        r"consolidated\s+statements?\s+of\s+operations",
        r"consolidated\s+statements?\s+of\s+income(?!\s+and)",
        r"consolidated\s+statements?\s+of\s+profit\s+or\s+loss",
        r"consolidated\s+statements?\s+of\s+profit\s+and\s+loss",
        r"consolidated\s+income\s+statements?",
        r"consolidated\s+statements?\s+of\s+earnings",
        # novo uses just "Income statement" w/ a breadcrumb above. don't anchor
        # to end-of-line because in 2-up layouts the line reads
        # "INCOME STATEMENT CASH FLOW STATEMENT".
        r"^income\s+statement\b",
    ],
    BALANCE_SHEET: [
        r"consolidated\s+balance\s+sheets?",
        r"consolidated\s+statements?\s+of\s+financial\s+position",
        r"^balance\s+sheets?\b",
    ],
    CASH_FLOW: [
        r"consolidated\s+statements?\s+of\s+cash\s+flows?",
        r"consolidated\s+cash\s+flows?\s+statements?",
        r"^statements?\s+of\s+cash\s+flows?",  # older novo wording
        r"^cash\s+flow\s+statements?\b",
    ],
}

# "4.7 Cash flow statement specifications" - looks like a header but it's a
# note title. we don't ban these outright (Schneider's "5.1 Consolidated..."
# is a real header) - they just need stronger evidence to be accepted.
_NOTE_LIKE_PREFIX = re.compile(r"^\s*\d+\.\d+\s+\S")

# evidence we're on a real statement page: currency + 2 year columns.
# something like "EUR million 2024 2023" or "DKK million Note 2024 2023 2022".
_TABLE_HEADER_RE = re.compile(
    r"(EUR|USD|DKK|CHF|GBP|\$|€|£|kr)\s*(million|thousand|m|bn|billion|in\s+millions|in\s+thousands)?"
    r".*?\b(20\d{2}|19\d{2})\b.*?\b(20\d{2}|19\d{2})\b",
    re.IGNORECASE,
)
# schneider URDs spell it out: "(in millions of euros)"
_TABLE_HEADER_LOOSE_RE = re.compile(
    r"\b(in\s+(millions?|thousands?)\s+of\s+(euros?|us\s+dollars?|swiss\s+francs?|danish\s+kroner?))\b"
    r"|year\s+ended\s+(december|31|march|june|september)"
    r"|(at|as\s+at|as\s+of)\s+(december|31)"
    r"|(EUR|USD|DKK|CHF|GBP|\$|€|£|kr)\s*million\s+\d{4}",
    re.IGNORECASE,
)

# stop walking forward when the next page's text contains any of these -
# means we crossed into the notes or the next statement.
END_OF_STATEMENT_PATTERNS = [
    r"notes\s+to\s+(the\s+)?consolidated\s+financial\s+statements",
    r"accompanying\s+notes",
    r"^the\s+accompanying\s+notes",
    r"consolidated\s+statements?\s+of\s+comprehensive\s+income",
    r"consolidated\s+statements?\s+of\s+changes\s+in\s+equity",
    r"consolidated\s+statements?\s+of\s+(stockholders|shareholders)'?\s+equity",
    r"consolidated\s+statements?\s+of\s+recognized\s+income",
]


@dataclass
class StatementPages:
    statement: str
    start_page: int    # 1-based
    end_page: int      # inclusive, 1-based
    matched_header: str
    pages_text: List[str] = field(default_factory=list)

    @property
    def dense_text(self) -> str:
        # what we actually feed to the llm. page markers help it tell which
        # row sits where if it ever needs to disambiguate.
        joined = []
        for i, t in enumerate(self.pages_text):
            joined.append(f"--- PDF page {self.start_page + i} ---\n{t}")
        return "\n".join(joined)


def _normalise(line: str) -> str:
    return re.sub(r"\s+", " ", line.strip().lower())


def _is_other_statement_header(line: str, exclude: str) -> bool:
    norm = _normalise(line)
    for stmt, patterns in HEADER_PATTERNS.items():
        if stmt == exclude:
            continue
        for p in patterns:
            if re.search(p, norm):
                return True
    return False


def _matches_header(line: str, statement: str) -> Optional[str]:
    norm = _normalise(line)
    for p in HEADER_PATTERNS[statement]:
        if re.search(p, norm):
            return p
    return None


def _page_has_table(text: str) -> bool:
    return bool(_TABLE_HEADER_RE.search(text) or _TABLE_HEADER_LOOSE_RE.search(text))


_NUMBER_RE = re.compile(r"\b\d[\d,.]*\b")


def _looks_like_standalone_header(line: str) -> bool:
    # filters out cross-references in body text like
    # "...as reported in our Consolidated Statements of Cash Flows for fiscal 2017".
    # real statement titles are short, no embedded numbers, no sentence-ending
    # punctuation.
    stripped = line.strip()
    if not stripped:
        return False
    if len(stripped) > 100:
        return False
    if stripped.endswith((".", ",", ";", ":")):
        return False
    # strip leading section number ("1. ", "5.1 ", "Note 3 ") before checking
    # for digits - urds prefix titles with chapter numbers.
    body = re.sub(
        r"^(?:note\s+)?\d+(?:\.\d+)*\.?\s+",
        "",
        stripped,
        flags=re.IGNORECASE,
    )
    if _NUMBER_RE.search(body):
        return False
    return True


def _find_header_in_page(text: str, statement: str) -> Optional[tuple[str, int]]:
    # accept a header line only if (a) it matches the regex, (b) looks like a
    # standalone heading, (c) isn't a TOC entry, (d) the next 8 lines have a
    # currency+years row right below.
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        m = _matches_header(line, statement)
        if not m:
            continue
        if not _looks_like_standalone_header(line):
            continue
        rstripped = line.rstrip()
        if re.search(r"\s+\d{2,4}$", rstripped):
            # TOC line like "5.1 Consolidated statement of income 504"
            continue
        window = "\n".join(lines[idx + 1: idx + 9])
        if _TABLE_HEADER_RE.search(window) or _TABLE_HEADER_LOOSE_RE.search(window):
            return m, idx
    return None


def _looks_like_end_of_statement(text: str) -> bool:
    head = "\n".join(text.splitlines()[:25]).lower()
    return any(re.search(p, head) for p in END_OF_STATEMENT_PATTERNS)


def locate_statements(
    pdf_path: Path,
    *,
    max_follow_pages: int = 4,
    page_window: Tuple[int, int] = (1, None),
    skip_pct: float = 0.20,
) -> Dict[str, StatementPages]:
    # skip the first 20% of pages - financial statements never appear that
    # early in any AR i've seen. set skip_pct=0 to scan everything.
    found: Dict[str, StatementPages] = {}
    with pdfplumber.open(pdf_path) as pdf:
        n_pages = len(pdf.pages)
        explicit_start = page_window[0]
        skip = int(n_pages * skip_pct) if explicit_start <= 1 else 0
        start_idx = max(skip, page_window[0] - 1)
        end_idx = n_pages if page_window[1] is None else min(page_window[1], n_pages)

        for i in range(start_idx, end_idx):
            page_text = pdf.pages[i].extract_text() or ""
            if not page_text:
                continue

            # 2-up layouts (novo pre-2020) can have IS + CF on the same page,
            # so don't break after the first hit.
            for stmt in STATEMENTS:
                if stmt in found:
                    continue
                hit = _find_header_in_page(page_text, stmt)
                if not hit:
                    continue
                matched, _line_idx = hit
                pages_text = [page_text]
                end_page = i + 1
                for j in range(i + 1, min(i + 1 + max_follow_pages, end_idx)):
                    next_text = pdf.pages[j].extract_text() or ""
                    if not next_text:
                        end_page = j + 1
                        pages_text.append("")
                        continue
                    first_line = next_text.splitlines()[0] if next_text.splitlines() else ""
                    if _is_other_statement_header(first_line, stmt):
                        break
                    if _looks_like_end_of_statement(next_text) and j > i + 1:
                        break
                    pages_text.append(next_text)
                    end_page = j + 1
                found[stmt] = StatementPages(
                    statement=stmt,
                    start_page=i + 1,
                    end_page=end_page,
                    matched_header=matched,
                    pages_text=pages_text,
                )

            if len(found) == len(STATEMENTS):
                break

    return found


def locate_with_toc_hint(pdf_path: Path) -> Dict[str, StatementPages]:
    # used to do a TOC-driven narrow scan; the per-page check is robust enough
    # now that a plain forward scan works fine. kept the name so imports don't break.
    return locate_statements(pdf_path)
