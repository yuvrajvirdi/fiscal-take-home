"""parse a single statement (the page slice the locator gave us) into json.

uses openai structured outputs - we hand it a pydantic schema and it gives
back exactly that shape. labels stay verbatim; nothing made up. the result
is cached on disk per (company, year, statement) so you only pay once.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import List, Literal, Optional

from openai import OpenAI
from pydantic import BaseModel, Field
from tenacity import retry, stop_after_attempt, wait_exponential_jitter

from .paths import EXTRACTED_DIR
from .pdf_locator import StatementPages

log = logging.getLogger(__name__)

DEFAULT_MODEL = os.environ.get("OPENAI_MODEL", "gpt-5.5")


# ---- schema ----
class Period(BaseModel):
    label: str = Field(..., description=(
        "the column header verbatim, e.g. 'Year ended December 31, 2024' / "
        "'31 December 2023' / 'Full Year 2022'"))
    end_date: str = Field(..., description=(
        "iso date the period ends on, e.g. '2024-12-31'. for balance-sheet "
        "as-at columns this is the as-at date."))
    duration_months: int = Field(..., description=(
        "12 for annual periods (IS / CF); 0 for balance-sheet snapshots"))
    is_restated: bool = Field(False, description=(
        "true if the column header literally says 'restated' / 'as restated'"))


class Value(BaseModel):
    period_index: int = Field(..., description="0-based index into `periods`")
    value: Optional[float] = Field(None, description=(
        "number in the report's stated scale. null if cell is blank / '-' / "
        "'—' / 'N/A'. parens means negative."))


class LineItem(BaseModel):
    label: str = Field(..., description=(
        "verbatim label as printed - same caps, same punctuation. don't reformat."))
    indent_level: int = Field(0, description=(
        "0 = top-level, 1 = one tab in, etc. read it off the printed indentation."))
    is_subtotal: bool = Field(False, description=(
        "true for totals/subtotals (Total revenues, Gross profit, Net income, "
        "Total assets, Net cash from operating activities, ...). usually bold "
        "or has a rule line above/below."))
    is_section_header: bool = Field(False, description=(
        "true for section headings with no numbers (Revenues, Operating "
        "expenses, Assets, ...)."))
    values: List[Value] = Field(default_factory=list)


class StatementExtraction(BaseModel):
    statement: Literal["income_statement", "balance_sheet", "cash_flow_statement"]
    currency: str = Field(..., description="iso code: EUR, USD, DKK, CHF, GBP")
    scale: Literal["units", "thousands", "millions", "billions"] = Field(
        ...,
        description=(
            "unit the numbers are in, taken from the table header. e.g. "
            "'(in millions of euros)' -> 'millions'."
        ),
    )
    periods: List[Period]
    line_items: List[LineItem]
    notes: str = Field("", description=(
        "anything weird worth flagging (restatement, accounting-standard "
        "change, etc). empty string if nothing."))


# ---- prompt ----
SYSTEM_PROMPT = """you are an expert financial-statement extractor. you take
the consolidated statement text from an annual report and return strict json
matching the schema.

rules:
- labels: VERBATIM. don't translate, abbreviate, or normalise. caps and
  punctuation must match what's printed.
- preserve top-to-bottom ordering.
- read indent_level off the printed indentation.
- is_subtotal=true for totals/subtotals (Total revenues, Gross profit,
  Income from operations, Net income, Total assets, Net cash from operating
  activities, ...).
- is_section_header=true for section headings with no numbers (Revenues,
  Operating expenses, Assets, Liabilities, ...).
- parenthesised numbers are negative. '-' / '—' / blank cell -> null.
- ignore PDF noise: page numbers, sidebar branding ('Life Is On'), chapter
  breadcrumbs, reversed text, the 'accompanying notes are an integral part'
  footer line.
- every line item must have one Value per Period. if a particular period is
  blank, emit Value with value=null - don't skip.
- balance sheet: usually 2 date columns. IS / CF: usually 2-3 year columns.
- currency + scale come from the table sub-header ('(in millions of euros)',
  'DKK million', '$ thousands'). use whatever it says, don't guess.
- DO NOT compute. only emit numbers literally printed in the source.

negative signs: '(123)' or '-123' or '–123' all -> -123.0."""


def build_user_prompt(sp: StatementPages, *, fiscal_year: int, company_name: str) -> str:
    statement_pretty = {
        "income_statement": "Consolidated Income Statement (statement of operations / profit or loss)",
        "balance_sheet": "Consolidated Balance Sheet (statement of financial position)",
        "cash_flow_statement": "Consolidated Statement of Cash Flows",
    }[sp.statement]
    return f"""Company: {company_name}
Fiscal year of report: {fiscal_year}
Statement to extract: {statement_pretty}

The text below comes from the annual-report PDF, pages {sp.start_page}-{sp.end_page}.
Extract every line item appearing in this statement (and only this statement -
ignore any other tables on the page).

```
{sp.dense_text}
```

Return the structured JSON described in the schema."""


# ---- io ----
def extraction_path(company_slug: str, fiscal_year: int, statement: str) -> Path:
    d = EXTRACTED_DIR / company_slug
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{fiscal_year}__{statement}.json"


def _client() -> OpenAI:
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY not set; copy .env.example to .env or export it.")
    return OpenAI(api_key=api_key)


@retry(
    wait=wait_exponential_jitter(initial=2, max=30),
    stop=stop_after_attempt(4),
    reraise=True,
)
def _call_openai(client: OpenAI, model: str, system: str, user: str) -> StatementExtraction:
    # gpt-5.x rejects custom temperature - so we don't pass one. older models
    # default to temp=1 which is fine since response_format pins the schema.
    completion = client.beta.chat.completions.parse(
        model=model,
        messages=[
            {"role": "system", "content": system},
            {"role": "user",   "content": user},
        ],
        response_format=StatementExtraction,
    )
    msg = completion.choices[0].message
    if msg.refusal:
        raise RuntimeError(f"OpenAI refusal: {msg.refusal}")
    if msg.parsed is None:
        raise RuntimeError("OpenAI returned no parsed payload")
    return msg.parsed


def extract_statement(
    sp: StatementPages,
    *,
    company_slug: str,
    company_name: str,
    fiscal_year: int,
    source_pdf: Path,
    model: str = DEFAULT_MODEL,
    skip_if_cached: bool = True,
) -> StatementExtraction:
    out_path = extraction_path(company_slug, fiscal_year, sp.statement)
    if skip_if_cached and out_path.exists():
        log.info("[%s] cached: %s", company_slug, out_path.name)
        return StatementExtraction.model_validate_json(out_path.read_text())

    user = build_user_prompt(sp, fiscal_year=fiscal_year, company_name=company_name)
    log.info("[%s] LLM extract %s/%s pages %d-%d (%d chars)",
             company_slug, fiscal_year, sp.statement, sp.start_page, sp.end_page,
             len(sp.dense_text))
    extraction = _call_openai(_client(), model, SYSTEM_PROMPT, user)

    payload = extraction.model_dump(mode="json")
    payload["_source"] = {
        "company_slug": company_slug,
        "fiscal_year": fiscal_year,
        "statement": sp.statement,
        "pdf_path": str(source_pdf),
        "pdf_pages": [sp.start_page, sp.end_page],
        "matched_header_pattern": sp.matched_header,
        "model": model,
        "prompt_sha1": hashlib.sha1((SYSTEM_PROMPT + user).encode()).hexdigest()[:12],
    }
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False))
    return extraction
