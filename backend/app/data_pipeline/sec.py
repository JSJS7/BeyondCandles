"""Extract, audit and import reported SEC facts for the frozen company catalogue."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
from itertools import pairwise

from sqlalchemy import bindparam, select
from sqlalchemy.dialects.postgresql import insert

from app.annual_financials import annual_periods
from app.data_pipeline.eps_review import reviewed_eps_records
from app.data_pipeline.identifiers import IDENTIFIERS
from app.data_pipeline.metric_history_build import rebuild_history
from app.data_pipeline.sec_cache import CACHE
from app.data_pipeline.sec_catalogue import identifiers, load_all_sec
from app.data_pipeline.sec_facts import METRICS, WINDOW_YEARS, extract_facts
from app.data_pipeline.sec_history import (
    HISTORY_INDEX,
    history_eligible,
    prepare_automatic_facts,
    prepare_company_facts,
    prepare_report_column_facts,
)
from app.data_pipeline.source_files import ROOT, read_json, write_json
from app.metric_history import version_reviews
from app.models import Company, FinancialFact

HISTORICAL_IDENTITIES = {
    "XOM": {
        "cik": "0000034088",
        "name": "EXXON MOBIL CORP",
        "evidence": "https://www.sec.gov/Archives/edgar/data/34088/000003408825000010/xom-20241231.htm",
        "note": "2024 10-K identifies XOM. Current submissions tickers are empty after 2026 successor reorganization; keep historical issuer for 2015-2025 (the 2025 10-K, filed 2026-02-18, is under this CIK).",
    }
}


def audit_sec():
    issuers = identifiers()
    history_index = (
        read_json(HISTORY_INDEX) if HISTORY_INDEX.exists() else {"issuers": {}}
    )
    index, companies = load_all_sec()
    report = {
        "retrieved_at": index["retrieved_at"],
        "status": "catalogue_audit",
        "limitations": [
            "Coverage means reported facts exist, not complete comparable quarterly financial statements.",
            "Alternative revenue/net-income tags are retained separately; no automatic summing or mixing definitions.",
            "Later filings may restate earlier periods. Historical queries must filter filed date and select an explicit filing version.",
            "SEC filing date is not necessarily the earlier earnings announcement date; intraday availability is not modeled.",
            "Annual source-document reconciliation must be completed separately; it is not certified by this automatic audit.",
            "This audit performs no Q4 subtraction, P/E calculation or split normalization; the API normalizes EPS separately with data/eps-split-rules.json.",
        ],
        "companies": {},
    }
    for ticker, (entry, body) in companies:
        _, warnings = extract_facts(body)
        history = issuers.get(ticker, {}).get("history")
        raw_facts = prepare_company_facts(entry, body, history, history_index)
        facts = [fact for fact in raw_facts if fact["history_eligible"]]
        metrics = {}
        for metric in METRICS:
            selected = [fact for fact in facts if fact["metric"] == metric]
            by_period = defaultdict(list)
            by_filing_period = defaultdict(list)
            for fact in selected:
                period = (
                    fact["tag"],
                    fact["unit"],
                    fact["period_start"],
                    fact["period_end"],
                )
                filing_period = (
                    fact["unit"],
                    fact["period_start"],
                    fact["period_end"],
                    fact["accession"],
                )
                by_period[period].append(fact)
                by_filing_period[filing_period].append(fact)

            differing_definitions = 0
            for group in by_filing_period.values():
                reported_tags = {fact["tag"] for fact in group}
                reported_values = {fact["value"] for fact in group}
                if len(reported_tags) > 1 and len(reported_values) > 1:
                    differing_definitions += 1

            changed_periods = 0
            for group in by_period.values():
                if len({fact["value"] for fact in group}) > 1:
                    changed_periods += 1

            reported_years = {fact["period_end"].year for fact in selected}
            metrics[metric] = {
                "facts": len(selected),
                "calendar_end_years": sorted(reported_years),
                "missing_calendar_end_years": sorted(
                    set(WINDOW_YEARS) - reported_years
                ),
                "tags": sorted({fact["tag"] for fact in selected}),
                "period_kinds": dict(Counter(fact["period_kind"] for fact in selected)),
                "periods_with_changed_values": changed_periods,
                "filing_periods_with_differing_definitions": differing_definitions,
            }
            if differing_definitions:
                warnings.append(
                    f"{metric}: alternative tags have different values within {differing_definitions} filing-periods; select an explicit definition before computing ratios"
                )
        if ticker in HISTORICAL_IDENTITIES:
            warnings.append(HISTORICAL_IDENTITIES[ticker]["note"])
        if not body.get("facts", {}).get("us-gaap"):
            availability = "unsupported_taxonomy"
            warnings.append(
                "No US-GAAP facts; other taxonomies are not mapped to USD metrics."
            )
        elif not facts:
            availability = "no_matching_facts"
            warnings.append(
                "No supported facts in the selected period, forms and units."
            )
        else:
            availability = "available"
        report["companies"][ticker] = {
            "availability": availability,
            "cik": entry["cik"],
            "name": entry["name"],
            "source_sha256": entry["facts"]["sha256"],
            "raw_facts": len(raw_facts),
            "history_facts": len(facts),
            "excluded_facts": len(raw_facts) - len(facts),
            "history_note": history["note"] if history else None,
            "source_ciks": sorted({fact["source_cik"] for fact in raw_facts}),
            "metrics": metrics,
            "warnings": warnings,
        }
    write_json(ROOT / "data/processed/sec-catalogue-report.json", report)
    return report


def fact_key(fact):
    """Identify a reported fact independently of its download or numeric value."""
    return (
        fact["source_cik"],
        fact["metric"],
        fact["taxonomy"],
        fact["tag"],
        fact["unit"],
        fact["period_start"],
        fact["period_end"],
        fact["accession"],
    )


def prepare_all_company_facts():
    """Return the facts the cached SEC files and rules define, by company."""

    issuers = identifiers()
    history_index = (
        read_json(HISTORY_INDEX) if HISTORY_INDEX.exists() else {"issuers": {}}
    )
    eps_records = reviewed_eps_records()
    reviews = version_reviews()
    _, companies = load_all_sec()
    prepared = {}
    for ticker, (entry, body) in companies:
        try:
            approved = issuers.get(ticker, {})
            if approved and approved["cik"] != entry["cik"]:
                raise ValueError("Primary CIK differs from approved identifiers")
            history = approved.get("history")
            facts = prepare_company_facts(entry, body, history, history_index)
            facts += prepare_automatic_facts(entry, body, history, history_index)
            facts += prepare_report_column_facts(
                entry, body, history, history_index, eps_records, reviews
            )
        except ValueError as exc:
            raise ValueError(f"{ticker}: {exc}") from exc
        prepared[ticker] = (entry, facts, history)
    return prepared


def fact_differences(expected_facts, stored_rows):
    """Compare one company's stored facts with the expected ones, field by field.

    Returns the identifying keys of facts that are missing, unexpected or changed.
    Unlike an import, this also compares history_eligible, which a reviewed rule change
    may alter: verification must notice when an import was not run afterwards.
    """
    stored_by_key = {fact_key(row): row for row in stored_rows}
    expected_by_key = {fact_key(fact): fact for fact in expected_facts}
    missing = sorted(set(expected_by_key) - set(stored_by_key), key=str)
    unexpected = sorted(set(stored_by_key) - set(expected_by_key), key=str)
    changed = []
    for key, fact in expected_by_key.items():
        stored = stored_by_key.get(key)
        if stored is None:
            continue
        if any(stored[column] != value for column, value in fact.items()):
            changed.append(key)
    return {
        "missing": missing,
        "unexpected": unexpected,
        "changed": sorted(changed, key=str),
    }


def verify_stored_facts(connection):
    """Fail unless the stored SEC facts equal those from the cache; return their count."""

    prepared = prepare_all_company_facts()
    companies = connection.execute(
        select(Company.id, Company.ticker, Company.cik)
    ).all()
    problems = []
    checked = 0
    for company in companies:
        stored_rows = (
            connection.execute(
                select(FinancialFact.__table__).where(
                    FinancialFact.company_id == company.id
                )
            )
            .mappings()
            .all()
        )
        if company.ticker not in prepared:
            if stored_rows:
                problems.append(f"{company.ticker}: facts outside the SEC catalogue")
            continue
        entry, facts, _ = prepared[company.ticker]
        if company.cik != entry["cik"]:
            problems.append(f"{company.ticker}: stored CIK differs")
        differences = fact_differences(facts, stored_rows)
        checked += len(stored_rows)
        for kind, keys in differences.items():
            if keys:
                problems.append(
                    f"{company.ticker}: {len(keys)} {kind}, first {keys[0]}"
                )
    tickers = {company.ticker for company in companies}
    for ticker in sorted(set(prepared) - tickers):
        problems.append(f"{ticker}: company missing from the database")
    if problems:
        shown = "; ".join(problems[:5])
        raise ValueError(
            f"Stored SEC facts differ from the cached sources in {len(problems)} "
            f"places: {shown}"
        )
    return checked


def import_sec():
    from app.database import engine, lock_data_imports

    prepared = prepare_all_company_facts()
    summary = {}
    with engine.begin() as connection:
        lock_data_imports(connection)
        for ticker, (entry, facts, history) in prepared.items():
            company = (
                connection.execute(
                    select(Company.__table__).where(Company.ticker == ticker)
                )
                .mappings()
                .first()
            )
            if not company:
                raise ValueError(f"Import the price catalogue first: {ticker}")
            if company["cik"] and company["cik"] != entry["cik"]:
                raise ValueError(f"Existing CIK conflict: {ticker}")
            connection.execute(
                Company.__table__.update()
                .where(Company.id == company["id"])
                .values(
                    cik=entry["cik"],
                    financial_history_note=history["note"] if history else None,
                )
            )
            existing = (
                connection.execute(
                    select(FinancialFact.__table__).where(
                        FinancialFact.company_id == company["id"]
                    )
                )
                .mappings()
                .all()
            )
            existing_by_key = {fact_key(fact): fact for fact in existing}
            # Membership may change after a reviewed rule update; source values never change.
            membership_updates = []
            for stored in existing:
                eligible = history_eligible(stored, entry["cik"], history)
                if stored["history_eligible"] != eligible:
                    membership_updates.append(
                        {"fact_id": stored["id"], "eligible": eligible}
                    )
            if membership_updates:
                connection.execute(
                    FinancialFact.__table__.update()
                    .where(FinancialFact.id == bindparam("fact_id"))
                    .values(history_eligible=bindparam("eligible")),
                    membership_updates,
                )
            inserted = 0
            for offset in range(0, len(facts), 500):
                batch = []
                for fact in facts[offset : offset + 500]:
                    stored_fact = existing_by_key.get(fact_key(fact))
                    if stored_fact is not None:
                        if any(
                            stored_fact[column] != value
                            for column, value in fact.items()
                            if column != "history_eligible"
                        ):
                            raise ValueError(f"Conflicting stored SEC fact: {ticker}")
                    else:
                        batch.append(dict(fact, company_id=company["id"]))
                if batch:
                    connection.execute(insert(FinancialFact), batch)
                    inserted += len(batch)
            result = {
                "ticker": ticker,
                "facts": len(facts),
                "inserted": inserted,
                "history_updated": len(membership_updates),
                "status": "completed",
            }
            summary[ticker] = result
        # The derived point-in-time history must never describe other facts.
        history = rebuild_history(connection)
    return {"companies": summary, "history": history}


def needs_period_review(period_count, missing, overlaps, unverified):
    """Flag overlapping, unlabelled or missing annual periods of one company.

    A missing fiscal-year label is accepted only with one period per window year: a
    company whose fiscal year ends early in the next calendar year (e.g. HD) labels
    every period one year earlier, so its last window year has no label of its own.
    """
    has_gap = bool(missing) and period_count < len(WINDOW_YEARS)
    return bool(overlaps or unverified or has_gap)


def audit_history():
    """Screen the frozen catalogue; report scope limits and unresolved period issues."""

    issuers = identifiers()
    document = read_json(IDENTIFIERS)
    index = read_json(HISTORY_INDEX) if HISTORY_INDEX.exists() else {"issuers": {}}
    _, companies = load_all_sec()
    report = {
        "status": "screened",
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "scope": "All selected issuers screened for name history, annual gaps and overlapping periods; this is not a certification of every historical corporate action.",
        "deferred": document.get("history_review", {}).get("deferred", {}),
        "companies": {},
    }
    totals = Counter()
    for ticker, (entry, body) in companies:
        history = issuers[ticker].get("history")
        facts = prepare_company_facts(entry, body, history, index)
        eligible = [fact for fact in facts if fact["history_eligible"]]
        periods = annual_periods(eligible)
        submission = read_json(CACHE / entry["submissions"]["file"])
        unverified = any(period.fiscal_year is None for period in periods)
        fiscal_years = {
            period.fiscal_year for period in periods if period.fiscal_year is not None
        }
        missing = None if unverified else sorted(set(WINDOW_YEARS) - fiscal_years)
        chronological = sorted(periods, key=lambda period: period.period_end)
        overlaps = []
        for earlier, later in pairwise(chronological):
            if later.period_start <= earlier.period_end:
                overlaps.append(
                    [
                        str(earlier.period_end),
                        str(later.period_start),
                        str(later.period_end),
                    ]
                )
        needs_review = needs_period_review(len(periods), missing, overlaps, unverified)
        status = "needs_review" if needs_review else "screened"
        if history and history["status"] == "needs_review":
            status = "needs_review"
        if ticker in report["deferred"]:
            status = "deferred_period_review"
        report["companies"][ticker] = {
            "status": status,
            "cik": entry["cik"],
            "former_names": submission.get("formerNames", []),
            "note": history["note"] if history else None,
            "source_facts": len(facts),
            "history_facts": len(eligible),
            "excluded_facts": len(facts) - len(eligible),
            "annual_periods": len(periods),
            "fiscal_years": sorted(fiscal_years),
            "missing_fiscal_years": missing,
            "unverified_fiscal_years": unverified,
            "overlapping_periods": overlaps,
        }
        totals[status] += 1
        totals["source_facts"] += len(facts)
        totals["history_facts"] += len(eligible)
    report["totals"] = dict(totals)
    if totals["needs_review"]:
        report["status"] = "needs_review"
    write_json(ROOT / "data/processed/sec-history-report.json", report)
    return report
