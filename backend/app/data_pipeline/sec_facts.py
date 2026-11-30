"""Read reported facts from SEC companyfacts files and XBRL instances.

The tags imported for each metric, the window of period ends and the kinds of period
are defined here once; the audit, the import and every review read facts this way.
"""

from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from typing import cast

from app.annual_financials import ANNUAL_REPORT_FORMS, QUARTERLY_REPORT_FORMS
from app.automatic_metrics import (
    AUTOMATIC_METRICS,
    BALANCE_METRICS,
    COVER_SHARE_METRIC,
    SHARE_METRIC,
)
from app.data_pipeline.validation import number

# Annual and quarterly reports; other forms (8-K, S-1) are not imported.
REPORT_FORMS = ANNUAL_REPORT_FORMS + QUARTERLY_REPORT_FORMS
METRICS = {
    "revenue": (
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
        "SalesRevenueGoodsNet",
        "RegulatedAndUnregulatedOperatingRevenue",
        "RevenuesNetOfInterestExpense",
        "RevenuesExcludingInterestAndDividends",
        "SalesRevenueServicesNet",
        "RealEstateRevenueNet",
        "OilAndGasRevenue",
        "FoodAndBeverageRevenue",
        "HealthCareOrganizationPatientServiceRevenueLessProvisionForBadDebts",
    ),
    "net_income": ("NetIncomeLoss", "ProfitLoss"),
    "eps_diluted": ("EarningsPerShareDiluted",),
    "equity": (
        "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
        "PartnersCapital",
    ),
    "operating_cash_flow": (
        "NetCashProvidedByUsedInOperatingActivities",
        "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
    ),
}


# Additional revenue facts are limited to reviewed issuers, not treated as
# universal revenue synonyms (advisory fees are only a component for many firms).
REVENUE_SOURCE_TAGS = {
    # Banks: net interest income plus noninterest income.
    "0000072971": ("InterestIncomeExpenseNet", "NoninterestIncome"),  # WFC
    "0000036104": ("InterestIncomeExpenseNet", "NoninterestIncome"),  # USB
    "0000927628": ("InterestIncomeExpenseNet", "NoninterestIncome"),  # COF
    "0000092230": ("InterestIncomeExpenseNet", "NoninterestIncome"),  # TFC
    "0001404912": ("InvestmentAdvisoryFees",),  # KKR
    # Nasdaq tags its revenues less transaction-based expenses as GrossProfit (M51).
    "0001120193": ("GrossProfit",),
    # Philip Morris: excise taxes, deducted from FY2015-FY2017 revenues that its filings
    # still showed including them (data_pipeline/revenue_review.py, NET_OF_EXCISE_FILINGS).
    "0001413329": ("ExciseAndSalesTaxes",),
}


# Annual periods ending in this window match the Benjaminpo price window.
WINDOW_START = date(2015, 1, 1)


WINDOW_END = date(2025, 12, 31)


WINDOW_YEARS = range(WINDOW_START.year, WINDOW_END.year + 1)


XBRLI = "{http://www.xbrl.org/2003/instance}"


XBRLDI = "{http://xbrl.org/2006/xbrldi}"


XSI = "{http://www.w3.org/2001/XMLSchema-instance}"


ISO4217 = "http://www.xbrl.org/2003/iso4217"


def usd_unit_ids(root, namespaces):
    """IDs of the instance units that are exactly iso4217:USD (not per share)."""
    units = set()
    for unit in root.findall(XBRLI + "unit"):
        measures = unit.findall(XBRLI + "measure")
        if len(unit) != 1 or len(measures) != 1:
            continue
        prefix, _, name = (measures[0].text or "").strip().partition(":")
        if name == "USD" and namespaces.get(prefix) == ISO4217:
            units.add(unit.attrib["id"])
    return units


def period_kind(start, end, instant=False):
    if instant:
        return "instant"
    days = (end - start).days + 1
    if 70 <= days <= 120:
        return "quarter"
    if 150 <= days <= 210:
        return "six_months_ytd"
    if 240 <= days <= 310:
        return "nine_months_ytd"
    if 330 <= days <= 380:
        return "annual"
    return "other_duration"


def extract_facts(body, metrics=None):
    facts = []
    warnings = []
    seen = {}
    taxonomy = body.get("facts", {}).get("us-gaap", {})
    for metric, tags in (METRICS if metrics is None else metrics).items():
        if metric == "revenue":
            tags = tags + REVENUE_SOURCE_TAGS.get(
                str(body.get("cik", "")).zfill(10), ()
            )
        expected_unit = "USD"
        if metric == "eps_diluted":
            expected_unit = "USD/shares"
        elif metric == SHARE_METRIC:
            expected_unit = "shares"
        for tag in tags:
            units = taxonomy.get(tag, {}).get("units", {})
            for unit, items in units.items():
                if unit != expected_unit:
                    warnings.append(f"Skipped non-target unit {tag}: {unit}")
                    continue
                for fact in items:
                    in_window = str(WINDOW_START) <= fact["end"] <= str(WINDOW_END)
                    if not in_window or fact.get("form") not in REPORT_FORMS:
                        continue
                    end = date.fromisoformat(fact["end"])
                    filed = date.fromisoformat(fact["filed"])
                    instant = metric == "equity" or metric in BALANCE_METRICS
                    if not instant and not fact.get("start"):
                        warnings.append(f"Missing start: {tag} {fact.get('accn')}")
                        continue
                    start = end if instant else date.fromisoformat(fact["start"])
                    if start > end or filed < end:
                        raise ValueError(f"Invalid SEC dates: {tag} {fact['accn']}")
                    value = number(str(fact["val"]), tag)
                    if (
                        abs(value) >= Decimal("1e28")
                        or cast(int, value.as_tuple().exponent) < -10
                    ):
                        raise ValueError(f"SEC value exceeds NUMERIC(38,10): {tag}")
                    row = {
                        "metric": metric,
                        "taxonomy": "us-gaap",
                        "tag": tag,
                        "unit": unit,
                        "value": value,
                        "period_start": start,
                        "period_end": end,
                        "filed": filed,
                        "accession": fact["accn"],
                        "form": fact["form"],
                        "fiscal_period": fact.get("fp"),
                        "period_kind": period_kind(start, end, instant),
                    }
                    key = (tag, unit, start, end, row["accession"])
                    if key in seen:
                        # Frame/fiscal-year labels may differ on identical reported facts.
                        if any(
                            seen[key][k] != row[k] for k in ("value", "filed", "form")
                        ):
                            raise ValueError(
                                f"Ambiguous values inside one filing: {key}"
                            )
                        continue
                    seen[key] = row
                    facts.append(row)
    return facts, sorted(set(warnings))


def filing_years(taxonomy):
    """Return {accession: (start, end)}, the fiscal year each annual report is for.

    A report repeats earlier years too; its own year is the annual period ending last
    before the filing. Later periods are forecasts, such as tax benefits expected in the
    next year (PG's report for FY2019). The facts of that year agree on its start, so
    the most frequent start is taken.
    """
    periods_by_accession = defaultdict(Counter)
    for tag_facts in taxonomy.values():
        for items in tag_facts.get("units", {}).values():
            for fact in items:
                if fact.get("form") not in ANNUAL_REPORT_FORMS:
                    continue
                if not fact.get("start"):
                    continue
                if fact["end"] > fact["filed"]:
                    continue
                start = date.fromisoformat(fact["start"])
                end = date.fromisoformat(fact["end"])
                if period_kind(start, end) == "annual":
                    periods_by_accession[fact["accn"]][(start, end)] += 1
    years = {}
    for accession, counts in periods_by_accession.items():
        last_end = max(end for _, end in counts)
        last_periods = [period for period in counts if period[1] == last_end]
        last_periods.sort(key=lambda period: (-counts[period], period[0]))
        years[accession] = last_periods[0]
    return years


def cover_share_facts(body):
    """Cover share counts of annual reports, each as a fact of the report's fiscal year.

    The cover states the shares outstanding on a day shortly before the filing. A cover
    tagged with several days (ADSK 2020 also tags 31.07.2019) counts with its latest day
    up to the filing. A report with no annual period of its own, such as an amendment
    of the cover alone, gives no fact.
    """
    tag = AUTOMATIC_METRICS[COVER_SHARE_METRIC][0]
    taxonomies = body.get("facts", {})
    cover_tag = taxonomies.get("dei", {}).get(tag, {})
    covers = cover_tag.get("units", {}).get("shares", [])
    latest_by_accession = {}
    for fact in covers:
        if fact.get("form") not in ANNUAL_REPORT_FORMS:
            continue
        if fact["end"] > fact["filed"]:
            continue
        current = latest_by_accession.get(fact["accn"])
        if current is None or fact["end"] > current["end"]:
            latest_by_accession[fact["accn"]] = fact
        elif fact["end"] == current["end"] and fact["val"] != current["val"]:
            raise ValueError(f"Ambiguous cover share counts: {fact['accn']}")
    years = filing_years(taxonomies.get("us-gaap", {}))
    facts = []
    for accession, fact in sorted(latest_by_accession.items()):
        if accession not in years:
            continue
        start, end = years[accession]
        if not WINDOW_START <= end <= WINDOW_END:
            continue
        facts.append(
            {
                "metric": COVER_SHARE_METRIC,
                "taxonomy": "dei",
                "tag": tag,
                "unit": "shares",
                "value": number(str(fact["val"]), tag),
                "period_start": start,
                "period_end": end,
                "filed": date.fromisoformat(fact["filed"]),
                "accession": accession,
                "form": fact["form"],
                "fiscal_period": fact.get("fp"),
                "period_kind": "annual",
            }
        )
    return facts


CUSTOM_REVENUE_TAGS = {
    ("bac", "RevenuesNetOfInterestExpenseBeforeProvisionForLoanLoss"),
    ("xom", "SalesAndOtherOperatingRevenueIncludingSalesBasedTaxes"),
    ("xom", "TotalRevenuesAndOtherIncome"),
    ("bk", "TotalRevenuesIncludingRevenueGeneratedByVariableInterestEntities"),
    ("amp", "NetRevenues"),
    # American Express 10-Ks for 2015 and 2016, before the us-gaap concept.
    ("axp", "TotalRevenuesNetOfInterestExpense"),
    # Intercontinental Exchange: revenues less transaction-based expenses (M51).
    ("ice", "RevenuesLessTransactionBasedExpenses"),
}
