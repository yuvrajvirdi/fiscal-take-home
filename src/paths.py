"""where stuff lives on disk. every other module reads paths from here."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

PDF_DIR = DATA / "pdfs"             # the actual annual report pdfs we download
MANIFEST_DIR = DATA / "manifests"   # one json per company w/ every pdf we found
EXTRACTED_DIR = DATA / "extracted"  # raw llm extractions, per (company, year, statement)
OUTPUT_DIR = DATA / "outputs"       # final compiled tables (csv/xlsx/md)

for _p in (PDF_DIR, MANIFEST_DIR, EXTRACTED_DIR, OUTPUT_DIR):
    _p.mkdir(parents=True, exist_ok=True)
