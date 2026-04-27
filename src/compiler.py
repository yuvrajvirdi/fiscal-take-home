"""mash all the per-year extractions for one statement into a single 10y table.

handles the two bonus reqs from the brief:
    - latest restated wins: walk reports newest -> oldest, only fill a
      (row, period) cell if no newer report has filled it
    - dedup + canonical ordering: latest report owns the labels and order,
      older reports' rows are matched in via norm + synonyms + fuzzy match,
      anything unmatched lands at the bottom

a couple extra fixes so the output isn't ugly across years:
    - scale normalisation (asml 2016 was filed in thousands; modern asml
      is millions) so old columns aren't 1000x outliers
    - sign normalisation (novo pre-2019 printed expenses as positives,
      modern reports use negatives) so the math works in every column
"""

from __future__ import annotations

import json
import logging
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from rapidfuzz import fuzz, process

from .llm_extractor import StatementExtraction
from .paths import EXTRACTED_DIR

log = logging.getLogger(__name__)


@dataclass
class CompiledRow:
    label: str
    indent_level: int = 0
    is_subtotal: bool = False
    is_section_header: bool = False
    sources: List[int] = field(default_factory=list)  # report years that used this label


@dataclass
class Cell:
    value: Optional[float]
    source_report_year: int
    source_period_label: str
    is_restated_in_source: bool = False


@dataclass
class CompiledStatement:
    company_slug: str
    statement: str
    currency: str
    scale: str
    periods: List[str]                                # left-to-right, oldest -> newest
    period_meta: Dict[str, Dict[str, object]]
    rows: List[CompiledRow]
    grid: List[List[Optional[Cell]]]                  # rows x periods


# ---- io ----
def load_extractions(company_slug: str, statement: str) -> Dict[int, StatementExtraction]:
    out: Dict[int, StatementExtraction] = {}
    folder = EXTRACTED_DIR / company_slug
    if not folder.exists():
        return out
    for p in folder.glob(f"*__{statement}.json"):
        m = re.match(r"^(\d{4})__", p.name)
        if not m:
            continue
        try:
            payload = json.loads(p.read_text())
            payload.pop("_source", None)
            out[int(m.group(1))] = StatementExtraction.model_validate(payload)
        except Exception:
            log.exception("failed to load %s", p)
    return out


# ---- helpers ----
# common renamings across years. when a report uses one of these the
# normaliser maps it to the canonical key on the right, so 'Operating income'
# (asml 2016 IFRS-statutory) and 'Income from operations' (asml 2017+ US GAAP)
# end up on the same row.
# keys are already lowercased + colon-stripped, so no need to re-normalise.
_SYNONYMS: Dict[str, str] = {
    # top line
    "revenue": "net sales",
    "revenues": "net sales",
    "total revenue": "net sales",
    "total revenues": "net sales",
    "total net sales": "net sales",
    "sales": "net sales",
    # operating profit
    "operating income": "income from operations",
    "operating profit": "income from operations",
    "income from operating activities": "income from operations",
    "result from operating activities": "income from operations",
    "operating income (loss)": "income from operations",
    # pretax
    "profit before income taxes": "income before income taxes",
    "profit before tax": "income before income taxes",
    "earnings before income taxes": "income before income taxes",
    "profit from continuing operations before income tax": "income before income taxes",
    # tax
    "provision for income taxes": "income tax expense",
    "income taxes": "income tax expense",
    "income tax": "income tax expense",
    "tax on income": "income tax expense",
    "tax expense": "income tax expense",
    "tax for the year": "income tax expense",
    # bottom line
    "net profit": "net income",
    "profit for the year": "net income",
    "profit for the period": "net income",
    "net profit for the year": "net income",
    "net profit for the period": "net income",
    "result for the year": "net income",
    "result for the period": "net income",
    # equity method
    "share of profit of associates": "profit from equity method investments",
    "share of profit/(loss) of associates": "profit from equity method investments",
    "share of profit/(loss) of associates and joint ventures": "profit from equity method investments",
    "profit (loss) related to equity method investments": "profit from equity method investments",
    # finance income / costs
    "finance income": "interest income",
    "finance cost": "interest expense",
    "finance costs": "interest expense",
    "interest expenses": "interest expense",
    # cash flow
    "net cash from operating activities": "net cash provided by operating activities",
    "net cash flow from operating activities": "net cash provided by operating activities",
    "cash generated from operations": "net cash provided by operating activities",
    "net cash used in operating activities": "net cash provided by operating activities",
    "net cash from investing activities": "net cash used in investing activities",
    "net cash flow from investing activities": "net cash used in investing activities",
    "net cash from financing activities": "net cash used in financing activities",
    "net cash flow from financing activities": "net cash used in financing activities",
    # balance sheet
    "total equity and liabilities": "total liabilities and shareholders' equity",
    "total liabilities and equity": "total liabilities and shareholders' equity",
    "total liabilities and shareholders equity": "total liabilities and shareholders' equity",
}


# older PDFs render fi/fl/ffi/ffl ligatures as separate chars w/ a hairline
# space, so pdfplumber spits out 'Profi t', 'fi nance', 'classifi cation'.
# fix those before label comparison so they merge w/ their proper-spelled
# canonicals.
_LIGATURE_FIXES = [
    (re.compile(r"\bprofi\s+t\b", re.IGNORECASE), "profit"),
    (re.compile(r"\bfi\s+nanc", re.IGNORECASE), "financ"),
    (re.compile(r"\bfi\s+nal", re.IGNORECASE), "final"),
    (re.compile(r"\bfi\s+rst\b", re.IGNORECASE), "first"),
    (re.compile(r"\bclassifi\s+cation", re.IGNORECASE), "classification"),
    (re.compile(r"\bdefi\s+ned\b", re.IGNORECASE), "defined"),
    (re.compile(r"\bdefi\s+nition", re.IGNORECASE), "definition"),
    (re.compile(r"\bidentifi\s+ed\b", re.IGNORECASE), "identified"),
    (re.compile(r"\bspecifi\s+c\b", re.IGNORECASE), "specific"),
    (re.compile(r"\bsignifi\s+cant\b", re.IGNORECASE), "significant"),
    (re.compile(r"\bnotifi\s+cation", re.IGNORECASE), "notification"),
    (re.compile(r"\breflfl?\s+ect", re.IGNORECASE), "reflect"),
]


def _norm_label(s: str) -> str:
    s = s.lower().strip()
    # ligature fix before whitespace collapse
    for rx, repl in _LIGATURE_FIXES:
        s = rx.sub(repl, s)
    s = re.sub(r"\s+", " ", s)
    s = s.rstrip(":.").strip()
    # strip trailing footnote markers like "1", "2,3", "*"
    s = re.sub(r"\s*[*†‡§]+\s*$", "", s)
    s = re.sub(r"\s+\d+(\s*,\s*\d+)*\s*$", "", s)
    s = re.sub(r"\s*\(.*?\)$", "", s)  # drop trailing parenthetical
    s = s.strip()
    return _SYNONYMS.get(s, s)


# scale conversion factors. we normalise everything to target_scale
# (millions by default - matches what every modern european issuer uses).
_SCALE_FACTOR = {
    "units":     1.0,
    "thousands": 1_000.0,
    "millions":  1_000_000.0,
    "billions":  1_000_000_000.0,
}


def _scale_multiplier(from_scale: str, to_scale: str) -> float:
    f = _SCALE_FACTOR.get(from_scale.lower(), 1_000_000.0)
    t = _SCALE_FACTOR.get(to_scale.lower(), 1_000_000.0)
    return f / t


def _period_key(end_date: str, duration_months: int) -> str:
    # IS / CF -> 'FY2024'. balance sheet -> 'AsAt 2024-12-31'.
    if duration_months >= 12:
        if end_date.endswith("-12-31"):
            return f"FY{end_date[:4]}"
        return f"FY{end_date[:4]} (ended {end_date})"
    if duration_months == 0:
        return f"AsAt {end_date}"
    return f"P{duration_months}M ending {end_date}"


def _period_sort_key(period_key: str) -> Tuple[int, str]:
    # sort by year ascending; FY before AsAt for the same year
    m = re.search(r"(20\d{2}|19\d{2})", period_key)
    year = int(m.group(1)) if m else 0
    bucket = 0 if period_key.startswith("FY") else 1
    return (year, str(bucket) + period_key)


# ---- compile ----
def compile_statement(
    company_slug: str,
    statement: str,
    *,
    extractions: Optional[Dict[int, StatementExtraction]] = None,
    fuzzy_threshold: int = 88,
    target_scale: str = "millions",
) -> CompiledStatement:
    extractions = extractions or load_extractions(company_slug, statement)
    if not extractions:
        raise ValueError(f"no extractions for {company_slug}/{statement}")

    # newest report owns the canonical labels + order
    years_desc = sorted(extractions.keys(), reverse=True)
    canonical_year = years_desc[0]
    canonical_extr = extractions[canonical_year]

    canonical_rows: List[CompiledRow] = []
    canonical_norm_to_idx: "OrderedDict[str, int]" = OrderedDict()
    for li in canonical_extr.line_items:
        norm = _norm_label(li.label)
        if norm in canonical_norm_to_idx:
            continue
        canonical_norm_to_idx[norm] = len(canonical_rows)
        canonical_rows.append(CompiledRow(
            label=li.label,
            indent_level=li.indent_level,
            is_subtotal=li.is_subtotal,
            is_section_header=li.is_section_header,
            sources=[canonical_year],
        ))

    # collect every period observed across reports.
    # period_key -> {end_date, duration_months, latest_report_year, label_in_latest}
    periods_meta: Dict[str, Dict[str, object]] = {}
    # report_year -> { period_index -> period_key }
    period_index_map: Dict[int, Dict[int, str]] = {}
    for ry in years_desc:
        extr = extractions[ry]
        period_index_map[ry] = {}
        for idx, p in enumerate(extr.periods):
            key = _period_key(p.end_date, p.duration_months)
            period_index_map[ry][idx] = key
            existing = periods_meta.get(key)
            if not existing or existing["latest_report_year"] < ry:
                periods_meta[key] = {
                    "end_date": p.end_date,
                    "duration_months": p.duration_months,
                    "latest_report_year": ry,
                    "label_in_latest": p.label,
                }

    canonical_periods = sorted(periods_meta.keys(), key=_period_sort_key)
    period_to_col = {k: i for i, k in enumerate(canonical_periods)}

    # match each older report's items to a canonical row, fill the cells
    canonical_norm_keys = list(canonical_norm_to_idx.keys())
    grid: List[List[Optional[Cell]]] = [[None] * len(canonical_periods) for _ in canonical_rows]

    for ry in years_desc:
        extr = extractions[ry]
        for li in extr.line_items:
            norm = _norm_label(li.label)
            row_idx = canonical_norm_to_idx.get(norm)
            if row_idx is None:
                # try fuzzy match against canonical
                if canonical_norm_keys:
                    best = process.extractOne(
                        norm, canonical_norm_keys, scorer=fuzz.token_sort_ratio
                    )
                    if best and best[1] >= fuzzy_threshold:
                        row_idx = canonical_norm_to_idx[best[0]]
                if row_idx is None:
                    # nothing matched - tack it on at the bottom
                    row_idx = len(canonical_rows)
                    canonical_rows.append(CompiledRow(
                        label=li.label,
                        indent_level=li.indent_level,
                        is_subtotal=li.is_subtotal,
                        is_section_header=li.is_section_header,
                        sources=[ry],
                    ))
                    canonical_norm_to_idx[norm] = row_idx
                    canonical_norm_keys.append(norm)
                    grid.append([None] * len(canonical_periods))
            if ry not in canonical_rows[row_idx].sources:
                canonical_rows[row_idx].sources.append(ry)

            # fill cells, but only if a newer report hasn't already filled them
            scale_mult = _scale_multiplier(extr.scale, target_scale)
            # per-share / share-count rows aren't scale-affected
            label_lower = li.label.lower()
            looks_per_share = (
                "per share" in label_lower
                or "earnings per" in label_lower
                or "weighted average" in label_lower and "share" in label_lower
            )
            mult = 1.0 if looks_per_share else scale_mult
            for v in li.values:
                if v.period_index >= len(extr.periods):
                    continue
                period_key = period_index_map[ry][v.period_index]
                col = period_to_col[period_key]
                if grid[row_idx][col] is not None:
                    continue  # newer report already filled this
                value = v.value if v.value is None else v.value * mult
                grid[row_idx][col] = Cell(
                    value=value,
                    source_report_year=ry,
                    source_period_label=extr.periods[v.period_index].label,
                    is_restated_in_source=extr.periods[v.period_index].is_restated,
                )

    # ---- sign-convention pass ----
    # some issuers (novo pre-2019) print expenses as positives w/ implicit
    # subtraction. modern reports show the same lines negative. for any row
    # where the latest report consistently shows it negative, flip any older
    # positives so the math works in every column.
    for r_idx, row in enumerate(canonical_rows):
        if row.is_section_header:
            continue
        cells_in_canonical = [
            grid[r_idx][c]
            for c in range(len(canonical_periods))
            if grid[r_idx][c] is not None
            and grid[r_idx][c].source_report_year == canonical_year
            and grid[r_idx][c].value is not None
        ]
        if not cells_in_canonical:
            continue
        # need >=2 ref points to be confident
        signs = [(-1 if c.value < 0 else 1) for c in cells_in_canonical]
        if len(signs) < 2:
            continue
        if not all(s == -1 for s in signs):
            continue  # canonical doesn't consistently treat this row as an expense
        for c in range(len(canonical_periods)):
            cell = grid[r_idx][c]
            if cell is None or cell.value is None:
                continue
            if cell.source_report_year == canonical_year:
                continue  # already from canonical
            if cell.value > 0:
                cell.value = -cell.value

    return CompiledStatement(
        company_slug=company_slug,
        statement=statement,
        currency=canonical_extr.currency,
        scale=target_scale,
        periods=canonical_periods,
        period_meta={k: {kk: vv for kk, vv in v.items() if kk != "latest_report_year"}
                     for k, v in periods_meta.items()},
        rows=canonical_rows,
        grid=grid,
    )
