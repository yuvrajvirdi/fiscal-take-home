# fiscal.ai take-home

Scrape investor-relations PDFs from a few european companies, find the income statement / balance sheet / cash flow inside each annual report, pull every line item out exactly as the company prints it, and stitch 10 years of those into one table per statement.

End output: 9 tables (3 companies × 3 statements) in `data/outputs/` as csv / xlsx / markdown, formatted to match the tesla-style template the brief shows.

## COMPANIES

Picked 3 EU large-caps with very different statement layouts so the parser is actually exercised, not just three dutch payments companies:

| company | country | ticker | accounting | ir page |
|---|---|---|---|---|
| **asml holding** | netherlands | ASML | US-GAAP (form 20-F) | <https://www.asml.com/en/investors/annual-report> |
| **novo nordisk** | denmark | NOVO-B / NVO | IFRS | <https://www.novonordisk.com/investors/annual-report.html> |
| **schneider electric** | france | SU | IFRS (URD format) | <https://www.se.com/ww/en/about-us/investor-relations/regulatory-information/annual-reports/> |

Why these three:
- asml prints clean US-GAAP statements over 1-4 pages
- novo's pre-2020 ARs use a 2-up layout where IS and CF sit side by side on the same page. the locator + extractor have to handle that.
- schneider's URD is a single ~600-page pdf with rotated sidebar text and the consolidated statements buried near page ~500. tests the locator on a noisy pdf.

## HOW TO RUN

### setup

```bash
# clone / cd in, then
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# put your real key in .env. default model is gpt-5.5; OPENAI_MODEL overrides it.
echo "OPENAI_API_KEY=sk-..." >> .env
```

### one-shot

```bash
python run.py
```

It will:
1. crawl each ir site, classify every pdf it finds, download the annual reports → `data/pdfs/<slug>/` and `data/manifests/<slug>.json`
2. for each AR, find the IS / BS / CF pages and ship them off to gpt-5.5 → cached as `data/extracted/<slug>/<year>__<statement>.json`
3. merge across years, dedupe / reorder, normalise scale + sign, write the final tables → `data/outputs/<slug>/`

Scraper skips pdfs already on disk. extractor caches per (company, year, statement) so re-running is basically free unless you pass `--force`. compiler always rebuilds from the cached extractions.

### One company at a time

```bash
python run.py --slug asml
python run.py --slug schneider-electric --workers 12
```

### Just one stage

```bash
python scripts/01_scrape.py                          # download + classify
python scripts/02_extract.py --workers 12            # parallel llm extraction
python scripts/02_extract.py --force --slug asml     # re-extract one company
python scripts/03_compile.py --periods 10            # rebuild final tables
```

### Nuke everything and start over

```bash
rm -rf data/pdfs data/manifests data/extracted data/outputs
python run.py
```

## REPO LAYOUT

```
.
├── run.py                          # the wrapper that runs all 3 stages
├── requirements.txt
├── .env.example
├── src/
│   ├── companies.py                # hardcoded company info + ir seed urls
│   ├── paths.py                    # where stuff lives on disk
│   ├── scraper.py                  # discover + classify + download pdfs
│   ├── pdf_locator.py              # find the IS / BS / CF pages in a pdf
│   ├── llm_extractor.py            # openai structured outputs + pydantic schema
│   ├── compiler.py                 # merge across years, dedupe, normalise
│   └── exporter.py                 # csv / xlsx / md writers
├── scripts/
│   ├── 01_scrape.py
│   ├── 02_extract.py
│   └── 03_compile.py
└── data/
    ├── manifests/<slug>.json       # every pdf we found, classified
    ├── pdfs/<slug>/                # downloaded annual reports (gitignored)
    ├── extracted/<slug>/           # per-(year, statement) json
    └── outputs/<slug>/             # final tables
```

## HOW IT WORKS

### 1. Scrape + classify (`src/scraper.py`)

walks each company's ir seed urls, sniffs out every pdf link, plus a curated list of direct urls for stuff that isn't reachable from any static html page (schneider's archive page is js-only, asml's 2025 lives on a different cdn, etc.).

every pdf gets a `doc_type` from a list of url/filename keyword rules: `annual_report`, `form_20f`, `half_year_report`, `quarterly_report`, `earnings_release`, `investor_presentation`, `corporate_governance`, `remuneration_report`, `tax_report`, `sustainability_report`, `other`. ordering matters - unambiguous markers like `based-on-us-gaap` win first; the catch-all `annual_report` rule comes last.

if the same year has multiple AR variants (US-GAAP + IFRS + statutory for asml), a per-company tiebreaker picks one canonical version.

output is `data/manifests/<slug>.json` - everything we found, even the stuff we don't end up extracting (covers the secondary deliverable).

### 2. Find the statement pages (`src/pdf_locator.py`)

forward-scan the pdf with pdfplumber, skipping the first 20% (always boilerplate / strategic / TOC). on each page, look for one of a curated list of header phrases (`Consolidated Statement of Operations`, `Consolidated Balance Sheet`, etc.) and confirm there's an actual numeric table right below (currency + 2 year columns).

the "actual table" check is what stops us from grabbing toc entries or paragraph cross-references. then walk forward 1-4 more pages, but stop if we hit the next statement (Statement of Comprehensive Income, etc.) or the notes section.

coverage on the 33 ARs: 95/99 statements located.

### 3. Extract w/ openai (`src/llm_extractor.py`)

only the located 1-4 pages go to the model (default `gpt-5.5`, overridable via `OPENAI_MODEL`). uses `client.beta.chat.completions.parse` with a strict pydantic schema, so the response is parsed straight into typed objects.

prompt rules: keep labels VERBATIM, preserve order, mark subtotals + section headers, parens = negative, em-dash = null, ignore pdf noise (sidebar text, page footers, "the accompanying notes are an integral part" footer, etc.).

results are cached on disk, so if anything blows up mid-run, re-running picks up where it left off. pass `--force` to nuke the cache.

extraction calls are fanned out across a thread pool (default 8 workers), so all ~95 calls run concurrently instead of serially.

### 4. Merge across years (`src/compiler.py`)

both bonus reqs from the brief live here:

- **latest restated wins.** a 2024 AR usually restates 2023 and 2022 alongside the 2024 column. those restated numbers are more authoritative than what the original 2023 / 2022 reports said. so we walk reports newest → oldest and only fill a `(row, period)` cell if no newer report has filled it yet.
- **dedup + canonical order.** newest report owns the labels and the row order. older reports' rows are matched in via:
  1. label normalisation (lowercase, whitespace collapse, strip trailing footnote markers)
  2. ligature repair - older schneider URDs render `fi`/`fl` ligatures as separate chars w/ a hairline space, so pdfplumber emits `Profi t` / `fi nance` / `classifi cation`. we collapse those before comparing labels.
  3. a curated synonym map (`Provision for income taxes` → `Income tax expense`, `Operating income` → `Income from operations`, `Profit for the year` → `Net income`, `Net cash from operating activities` → `Net cash provided by operating activities`, ...)
  4. fuzzy match (rapidfuzz token-sort-ratio ≥ 88) for whatever's left
  
  anything that still doesn't match lands at the bottom of the table. displayed label is always the verbatim text from the latest report.

two extra normalisations so the tables don't look broken across years:

- **scale.** asml's 2016 statutory IFRS report is filed in **thousands** of EUR; modern asml is in **millions**. without this, 2016 income tax shows up as `-€387,922` next to `-€2,013` for 2025. every cell gets converted to a single target scale (millions) before display. per-share quantities (EPS, share counts) aren't scale-affected.
- **sign.** novo's pre-2019 reports print expenses as positive numbers (the minus is implicit in the column header). modern reports use explicit negatives. for any row where the latest report shows it consistently negative, we flip any older positives so the math (`Net sales − Cost of goods sold = Gross profit`) reconciles in every column.

### 5. Write output (`src/exporter.py`)

formatted to match the tesla template:

- column header `Dec 31, 2024 (12 Months)` for IS / CF, `Dec 31, 2024` for the balance sheet
- newest period on the left, oldest on the right
- currency-prefixed values: `€32,667.3`, `kr290,403`, `-€350`, em-dash for nulls
- bold section headers (`Revenues`, `Operating expenses`, ...) and subtotals (`Total revenues`, `Gross profit`, `Net income`, `Total assets`, ...)
- indented sub-items (`Basic` / `Diluted` under `Number of ordinary shares used in computing per share amounts`)
- share-count rows render plain (no currency); EPS rows take the prefix because per-share earnings are denominated in the reporting currency

3 files per statement: `<slug>__<statement>.csv`, `.xlsx`, `.md`.

## WHAT TO LOOK AT FIRST

`data/outputs/asml/asml__income_statement.md` is the cleanest demo - 10 fiscal years (2016 → 2025), every line item from gpt-5.5, latest-restated values throughout. open the matching `.xlsx` for the prettier rendering (frozen header, bold subtotals, accounting number format).

novo nordisk and schneider electric are in the same shape. each company's `data/manifests/<slug>.json` has the full inventory of every pdf we discovered + classified, including the supplementary stuff we don't extract (governance, remuneration, sustainability, etc.).
