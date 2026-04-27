"""turn a CompiledStatement into csv / xlsx / md, formatted to match the
tesla template:
    - column header 'Dec 31, 2024 (12 Months)' (or just 'Dec 31, 2024' for BS)
    - newest period on the left
    - currency-prefixed values, em-dash for null, leading-minus for negatives
    - bold section headers + subtotals, indented sub-items
    - share counts shown plain (no currency); EPS rows still get the prefix
"""

from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import List, Optional

import pandas as pd
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .compiler import CompiledStatement
from .paths import OUTPUT_DIR


PRETTY_STATEMENT = {
    "income_statement": "Income Statement",
    "balance_sheet": "Balance Sheet",
    "cash_flow_statement": "Cash Flow Statement",
}

# iso code -> symbol. unknown codes fall back to the raw code.
_CURRENCY_SYMBOL = {
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "JPY": "¥",
    "CNY": "¥",
    "CHF": "CHF",
    "DKK": "kr",
    "SEK": "kr",
    "NOK": "kr",
}


def _symbol(currency: str) -> str:
    return _CURRENCY_SYMBOL.get(currency.upper(), currency.upper())


def _trim_periods(cs: CompiledStatement, n: Optional[int]) -> List[str]:
    if n is None or n >= len(cs.periods):
        return cs.periods
    return cs.periods[-n:]


# ---- period header pretty-print ----
_FY_RE = re.compile(r"^FY(\d{4})$")
_FY_NOTE_RE = re.compile(r"^FY(\d{4}) \(ended (\d{4}-\d{2}-\d{2})\)$")
_ASAT_RE = re.compile(r"^AsAt (\d{4}-\d{2}-\d{2})$")
_PERIOD_RE = re.compile(r"^P(\d+)M ending (\d{4}-\d{2}-\d{2})$")

_MONTHS = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _pretty_period(key: str, statement: str) -> str:
    # 'FY2024' -> 'Dec 31, 2024 (12 Months)' (or just 'Dec 31, 2024' for BS)
    m = _FY_RE.match(key)
    if m:
        year = m.group(1)
        if statement == "balance_sheet":
            return f"Dec 31, {year}"
        return f"Dec 31, {year} (12 Months)"
    m = _FY_NOTE_RE.match(key)
    if m:
        end = m.group(2)
        y, mo, d = end.split("-")
        suffix = "" if statement == "balance_sheet" else " (12 Months)"
        return f"{_MONTHS[int(mo)]} {int(d)}, {y}{suffix}"
    m = _ASAT_RE.match(key)
    if m:
        y, mo, d = m.group(1).split("-")
        return f"{_MONTHS[int(mo)]} {int(d)}, {y}"
    m = _PERIOD_RE.match(key)
    if m:
        months, end = m.group(1), m.group(2)
        y, mo, d = end.split("-")
        return f"{_MONTHS[int(mo)]} {int(d)}, {y} ({months} Months)"
    return key


# ---- value formatting ----
def _format_value(v, currency_symbol: str, *, prefix: str = "") -> str:
    # tesla style: '$72,480' / '-$350' / '—'.
    # prefix='currency' -> use the symbol; anything else -> plain (for share counts)
    if v is None or (isinstance(v, float) and v != v):
        return "—"
    if not isinstance(v, (int, float)):
        return str(v)
    n = float(v)
    if abs(n - round(n)) < 1e-6:
        body = f"{int(round(abs(n))):,}"
    else:
        body = f"{abs(n):,.2f}".rstrip("0").rstrip(".")
    sign = "-" if n < 0 else ""
    pfx = currency_symbol if prefix == "currency" else ""
    return f"{sign}{pfx}{body}"


# rows whose values are unit counts (shares, headcount). never get currency.
_UNIT_ROW_PATTERNS = (
    re.compile(r"\bweighted[-\s]*average\s+(number\s+of\s+)?(ordinary|common)?\s*shares?\b", re.IGNORECASE),
    re.compile(r"\b(shares?\s+outstanding|shares?\s+(used|issued|authori[sz]ed)|shares?\s+\(in\s+(thousands|millions))\b", re.IGNORECASE),
    re.compile(r"^number of (ordinary|common|treasury|issued|outstanding) shares", re.IGNORECASE),
    re.compile(r"^(employees|headcount|full[-\s]*time equivalents|ftes?)\b", re.IGNORECASE),
)
# section headers whose children are unit counts. used so a bare 'Basic'/
# 'Diluted' under "Number of ordinary shares used..." renders plain instead
# of like an EPS value.
_UNIT_PARENT_PATTERNS = (
    re.compile(r"\bshares?\s+(used|outstanding|issued|authori[sz]ed)\b", re.IGNORECASE),
    re.compile(r"^number of (ordinary|common) shares", re.IGNORECASE),
    re.compile(r"weighted[-\s]*average\s+shares?", re.IGNORECASE),
)
# rows that are JUST 'Basic' or 'Diluted'. ambiguous - could be EPS
# (currency) or share count (plain). disambiguate by parent header.
_BARE_BASIC_DILUTED = re.compile(r"^\s*(basic|diluted)\s*$", re.IGNORECASE)


def _row_prefix_kind(label: str, indent_level: int, recent_unit_parent: bool) -> str:
    for pat in _UNIT_ROW_PATTERNS:
        if pat.search(label):
            return "plain"
    if _BARE_BASIC_DILUTED.match(label) and recent_unit_parent:
        return "plain"
    return "currency"


def _is_unit_parent(label: str) -> bool:
    return any(p.search(label) for p in _UNIT_PARENT_PATTERNS)


# ---- dataframe builders ----
def to_dataframe_raw(cs: CompiledStatement, *, n_periods: Optional[int] = 10) -> pd.DataFrame:
    # raw numeric values w/ None for missing. helper cols (is_subtotal,
    # is_section_header, indent_level) tacked on for downstream styling.
    keep_oldest_first = _trim_periods(cs, n_periods)
    keep = list(reversed(keep_oldest_first))  # newest first
    rows = []
    for r_idx, row in enumerate(cs.rows):
        record: dict = {"line_item": row.label}
        for p in keep:
            cell = cs.grid[r_idx][cs.periods.index(p)]
            record[p] = cell.value if cell else None
        record["is_subtotal"] = row.is_subtotal
        record["is_section_header"] = row.is_section_header
        record["indent_level"] = row.indent_level
        rows.append(record)
    return pd.DataFrame(rows)


def _row_prefix_kinds(raw: pd.DataFrame) -> List[str]:
    # one-pass over the rows to decide currency vs plain. tracks the most
    # recent indent=0 section header so we know when 'Basic'/'Diluted' is
    # nested under a share-count parent.
    kinds: List[str] = []
    recent_unit_parent = False
    for i in range(len(raw)):
        label = str(raw["line_item"].iat[i])
        is_hdr = bool(raw["is_section_header"].iat[i])
        lvl = int(raw["indent_level"].iat[i])
        if is_hdr:
            recent_unit_parent = _is_unit_parent(label)
            kinds.append("currency")  # value isn't used for headers anyway
            continue
        if lvl == 0:
            recent_unit_parent = False
        kinds.append(_row_prefix_kind(label, lvl, recent_unit_parent))
    return kinds


def to_dataframe_pretty(cs: CompiledStatement, *, n_periods: Optional[int] = 10) -> pd.DataFrame:
    raw = to_dataframe_raw(cs, n_periods=n_periods)
    sym = _symbol(cs.currency)
    kinds = _row_prefix_kinds(raw)
    period_cols = [c for c in raw.columns
                   if c not in ("line_item", "is_subtotal", "is_section_header", "indent_level")]
    out = pd.DataFrame()
    out["line_item"] = [
        ("    " * lvl) + lbl
        for lbl, lvl in zip(raw["line_item"], raw["indent_level"])
    ]
    for col in period_cols:
        pretty_col = _pretty_period(col, cs.statement)
        out[pretty_col] = [
            "" if hdr else _format_value(v, sym, prefix=kind)
            for v, hdr, kind in zip(raw[col], raw["is_section_header"], kinds)
        ]
    return out


# ---- csv ----
def to_csv(cs: CompiledStatement, path: Path, *, n_periods: Optional[int] = 10) -> None:
    to_dataframe_pretty(cs, n_periods=n_periods).to_csv(
        path, index=False, quoting=csv.QUOTE_MINIMAL
    )


# ---- xlsx ----
def to_xlsx(cs: CompiledStatement, path: Path, *, n_periods: Optional[int] = 10) -> None:
    raw = to_dataframe_raw(cs, n_periods=n_periods)
    flag_subtotal = raw["is_subtotal"].tolist()
    flag_header = raw["is_section_header"].tolist()
    indent_lvl = raw["indent_level"].tolist()
    period_cols = [c for c in raw.columns
                   if c not in ("line_item", "is_subtotal", "is_section_header", "indent_level")]
    sym = _symbol(cs.currency)

    sheet = PRETTY_STATEMENT.get(cs.statement, cs.statement)
    pretty_periods = [_pretty_period(c, cs.statement) for c in period_cols]
    cols_for_xlsx = ["Line item"] + pretty_periods

    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        # write header-only first; we do the body manually so we can style it.
        pd.DataFrame(columns=cols_for_xlsx).to_excel(writer, sheet_name=sheet, index=False)
        ws = writer.sheets[sheet]

        # title rows at the top
        ws.insert_rows(1, amount=2)
        ws.cell(row=1, column=1, value=f"{cs.company_slug.upper()}  -  {sheet}").font = Font(bold=True, size=14)
        ws.cell(row=2, column=1, value=f"Reported in {sym}, {cs.scale}").font = Font(italic=True)

        # header row (now at row 3 after the inserts)
        header_row = 3
        for col_idx, header in enumerate(cols_for_xlsx, start=1):
            c = ws.cell(row=header_row, column=col_idx, value=header)
            c.font = Font(bold=True)
            c.fill = PatternFill("solid", fgColor="EEF2F6")
            c.alignment = Alignment(horizontal="left" if col_idx == 1 else "right",
                                    wrap_text=True)

        # body
        accounting_currency = f'_-"{sym}"* #,##0_-;-"{sym}"* #,##0_-;_-"{sym}"* "—"_-;_-@_-'
        accounting_plain    = '_-* #,##0_-;-* #,##0_-;_-* "—"_-;_-@_-'
        kinds = _row_prefix_kinds(raw)
        for i in range(len(raw)):
            r = header_row + 1 + i
            label = ("    " * indent_lvl[i]) + raw["line_item"].iat[i]
            label_cell = ws.cell(row=r, column=1, value=label)
            if flag_header[i] or flag_subtotal[i]:
                label_cell.font = Font(bold=True)
            fmt = accounting_plain if kinds[i] == "plain" else accounting_currency
            for j, col in enumerate(period_cols, start=2):
                v = raw[col].iat[i]
                if flag_header[i]:
                    cell = ws.cell(row=r, column=j, value=None)
                else:
                    if v is None or (isinstance(v, float) and v != v):
                        cell = ws.cell(row=r, column=j, value="—")
                        cell.alignment = Alignment(horizontal="right")
                    else:
                        cell = ws.cell(row=r, column=j, value=float(v))
                        cell.number_format = fmt
                        cell.alignment = Alignment(horizontal="right")
                if flag_subtotal[i]:
                    cell.font = Font(bold=True)

        # widths + freeze
        ws.column_dimensions[get_column_letter(1)].width = 70
        for j in range(2, len(cols_for_xlsx) + 1):
            ws.column_dimensions[get_column_letter(j)].width = 22
        ws.freeze_panes = ws.cell(row=header_row + 1, column=2)


# ---- markdown ----
def to_markdown(cs: CompiledStatement, path: Path, *, n_periods: Optional[int] = 10) -> None:
    raw = to_dataframe_raw(cs, n_periods=n_periods)
    sym = _symbol(cs.currency)
    kinds = _row_prefix_kinds(raw)
    period_cols = [c for c in raw.columns
                   if c not in ("line_item", "is_subtotal", "is_section_header", "indent_level")]
    pretty_cols = [_pretty_period(c, cs.statement) for c in period_cols]

    lines: list[str] = []
    lines.append(f"# {cs.company_slug.upper()} - {PRETTY_STATEMENT.get(cs.statement, cs.statement)}")
    lines.append("")
    lines.append(f"_Reported in **{sym}**, {cs.scale}.  "
                 f"Values shown verbatim from the company's reports.  "
                 f"For overlapping periods we use the latest restated number._")
    lines.append("")
    lines.append("| Line item | " + " | ".join(pretty_cols) + " |")
    lines.append("|---" + ("|---:" * len(pretty_cols)) + "|")

    for i in range(len(raw)):
        lvl = raw["indent_level"].iat[i]
        prefix = "&nbsp;&nbsp;&nbsp;&nbsp;" * lvl
        label = prefix + raw["line_item"].iat[i]
        is_hdr = bool(raw["is_section_header"].iat[i])
        is_sub = bool(raw["is_subtotal"].iat[i])
        if is_hdr:
            label_md = f"**{label}**"
            cells = [""] * len(period_cols)
        else:
            label_md = f"**{label}**" if is_sub else label
            cells = [_format_value(raw[c].iat[i], sym, prefix=kinds[i]) for c in period_cols]
            if is_sub:
                cells = [f"**{c}**" if c and c != "—" else c for c in cells]
        lines.append("| " + label_md + " | " + " | ".join(cells) + " |")

    path.write_text("\n".join(lines))


def export_all(cs: CompiledStatement, *, n_periods: Optional[int] = 10) -> dict:
    base = OUTPUT_DIR / cs.company_slug
    base.mkdir(parents=True, exist_ok=True)
    paths = {
        "csv":  base / f"{cs.company_slug}__{cs.statement}.csv",
        "xlsx": base / f"{cs.company_slug}__{cs.statement}.xlsx",
        "md":   base / f"{cs.company_slug}__{cs.statement}.md",
    }
    to_csv(cs, paths["csv"], n_periods=n_periods)
    to_xlsx(cs, paths["xlsx"], n_periods=n_periods)
    to_markdown(cs, paths["md"], n_periods=n_periods)
    return paths
