"""hardcoded company info + ir seed urls.

picked 3 EU large-caps with very different statement layouts so the parser
gets exercised properly:
    - asml          (NL, US-GAAP semis)
    - novo nordisk  (DK, IFRS pharma)
    - schneider     (FR, IFRS URD)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List


@dataclass(frozen=True)
class Company:
    slug: str
    name: str
    ticker: str
    exchange: str
    country: str
    currency: str
    fiscal_year_end: str  # mm-dd
    ir_url: str
    seed_urls: List[str] = field(default_factory=list)
    known_pdf_urls: List[str] = field(default_factory=list)
    notes: str = ""


# ---- ASML ----
# each year has its own static archive page, so we just hit them all.
_ASML_YEARS = list(range(2015, 2026))  # 2015..2025
ASML = Company(
    slug="asml",
    name="ASML Holding N.V.",
    ticker="ASML",
    exchange="Euronext Amsterdam / Nasdaq",
    country="Netherlands",
    currency="EUR",
    fiscal_year_end="12-31",
    ir_url="https://www.asml.com/en/investors/annual-report",
    seed_urls=[
        "https://www.asml.com/en/investors/annual-report",
        *[f"https://www.asml.com/en/investors/annual-report/{y}" for y in _ASML_YEARS],
    ],
    known_pdf_urls=[
        # 2025 lives on a different cdn, not on any per-year archive page.
        "https://ourbrand.asml.com/m/71076aaad607de4d/original/asml-2025-annual-report-based-on-us-gaap.pdf",
    ],
    notes="we use the US-GAAP version (matches the tesla template more closely than the IFRS one).",
)


# ---- novo nordisk ----
# /sustainable-business/esg-portal/integrated-reporting.html lists every AR
# back to 2012 with relative hrefs. easy.
NOVO_NORDISK = Company(
    slug="novo-nordisk",
    name="Novo Nordisk A/S",
    ticker="NOVO-B",
    exchange="Nasdaq Copenhagen / NYSE (NVO)",
    country="Denmark",
    currency="DKK",
    fiscal_year_end="12-31",
    ir_url="https://www.novonordisk.com/investors/annual-report.html",
    seed_urls=[
        "https://www.novonordisk.com/investors/annual-report.html",
        "https://www.novonordisk.com/investors/financial-results.html",
        "https://www.novonordisk.com/sustainable-business/esg-portal/integrated-reporting.html",
    ],
    known_pdf_urls=[
        # filenames + folders are inconsistent across years; verified by GET.
        "https://www.novonordisk.com/content/dam/nncorp/global/en/investors/irmaterial/annual_report/2015/20150203_Annual%20Report%202014_UK.pdf",
        "https://www.novonordisk.com/content/dam/nncorp/global/en/investors/irmaterial/annual_report/2017/20170207_Novo%20Nordisk%20Annual%20Report%202016.pdf",
        "https://www.novonordisk.com/content/dam/nncorp/global/en/investors/irmaterial/annual_report/2018/NN-AR17_UK_Online1.pdf",
        "https://www.novonordisk.com/content/dam/nncorp/global/en/investors/irmaterial/annual_report/2019/NN-AR18_UK_Online.pdf",
        "https://www.novonordisk.com/content/dam/nncorp/global/en/investors/irmaterial/annual_report/2020/Novo-Nordisk-Annual-Report-2019.pdf",
        "https://www.novonordisk.com/content/dam/nncorp/global/en/investors/irmaterial/annual_report/2021/Novo-Nordisk-Annual-Report-2020.pdf",
        "https://www.novonordisk.com/content/dam/nncorp/global/en/investors/irmaterial/annual_report/2022/novo-nordisk-annual-report-2021.pdf",
        "https://www.novonordisk.com/content/dam/nncorp/global/en/investors/irmaterial/annual_report/2023/novo-nordisk-annual-report-2022.pdf",
        "https://www.novonordisk.com/content/dam/nncorp/global/en/investors/irmaterial/annual_report/2024/novo-nordisk-annual-report-2023.pdf",
        "https://www.novonordisk.com/content/dam/nncorp/global/en/investors/irmaterial/annual_report/2025/novo-nordisk-annual-report-2024.pdf",
    ],
    notes="reports in DKK million. we pull the integrated AR (not the 20-F).",
)


# ---- schneider electric ----
# archive page is JS-only (returns 403 to non-browser UAs anyway), so we just
# seed direct asset urls we know about.
SCHNEIDER_ELECTRIC = Company(
    slug="schneider-electric",
    name="Schneider Electric SE",
    ticker="SU",
    exchange="Euronext Paris",
    country="France",
    currency="EUR",
    fiscal_year_end="12-31",
    ir_url="https://www.se.com/ww/en/about-us/investor-relations/regulatory-information/annual-reports/",
    seed_urls=[
        "https://www.se.com/ww/en/about-us/investor-relations/regulatory-information/annual-reports/",
    ],
    known_pdf_urls=[
        "https://www.se.com/ww/en/Images/2017-annual-report_tcm564-52630.pdf",
        "https://www.se.com/ww/en/assets/564/document/69032/2018-annual-report.pdf",
        "https://www.se.com/ww/en/assets/564/document/124836/annual-report-2019-en.pdf",
        "https://www.se.com/ww/en/assets/564/document/197067/2020-universal-registration-document.pdf",
        "https://www.se.com/ww/en/assets/564/document/319364/2021-universal-registration-document.pdf",
        "https://www.se.com/ww/en/assets/564/document/394612/2022-universal-registration-document.pdf",
        "https://www.se.com/ww/en/assets/564/document/462018/2023-universal-registration-document.pdf",
        "https://www.se.com/ww/en/assets/564/document/510443/2024-universal-registration-document.pdf",
    ],
    notes="the URD is one giant ~600 page pdf w/ the consolidated statements buried near the end. pre-2019 was just called 'Registration Document'.",
)


COMPANIES: List[Company] = [ASML, NOVO_NORDISK, SCHNEIDER_ELECTRIC]


def get_company(slug: str) -> Company:
    for c in COMPANIES:
        if c.slug == slug:
            return c
    raise KeyError(f"unknown slug {slug!r}. known: {[c.slug for c in COMPANIES]}")
