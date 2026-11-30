"""Find and download the income statements of SEC filings, shared by the reviews.

The revenue, net income, fiscal-period and version reviews read the same primary
income statements, so they share one evidence index (its file name, from the first
review that used it, is revenue-evidence-index.json). Each review decides which filings
it needs; this module downloads their statement files through one request gate.
"""

import re
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock
from time import sleep

from app.data_pipeline.sec_cache import CACHE, RequestGate, verify_reference
from app.data_pipeline.source_files import write_json
from app.issuers import SOUTHERN_COMPANY_CIK

EVIDENCE_INDEX = CACHE / "revenue-evidence-index.json"


def income_statement_files(summary):
    """Restrict evidence to primary income/operations statements, not revenue notes."""
    reports = []
    combined_reports = []
    for report in ET.fromstring(summary).iter("Report"):
        fields = {child.tag: child.text or "" for child in report}
        name = fields.get("ShortName", "").lower()
        category = fields.get("MenuCategory")
        is_statement = category == "Statements"
        if category in ("Uncategorized", None, ""):
            is_statement = " - Statement - " in fields.get("LongName", "")
        if not is_statement or any(
            term in name
            for term in (
                "parenthetical",
                "quarterly results",
                "quarterly financial data",
            )
        ):
            continue
        if any(term in name for term in ("cash flow", "equity", "balance")):
            continue
        if not any(
            term in name
            for term in (
                "income",
                "operations",
                "earnings",
                "profit",
                "comprehensive loss",
            )
        ):
            continue
        filename = fields.get("HtmlFileName", "")
        if re.fullmatch(r"R\d+\.htm", filename):
            if "comprehensive" in name:
                combined_reports.append(filename)
            else:
                reports.append(filename)
    # A separate comprehensive-income statement usually has no revenue. Use it only
    # when the filer presents a combined statement and no ordinary income statement.
    return reports or combined_reports


def download_evidence(
    jobs,
    evidence,
    *,
    statement_selector=None,
    evidence_path=None,
):
    """Download the statements of the filings in `jobs`, {(cik, accession)}, into `evidence`.

    Overlaps network latency with four workers and one shared four-requests/second gate.
    A file already in the cache with its checksum is not downloaded again.
    """
    jobs = set(jobs)
    output_path = EVIDENCE_INDEX if evidence_path is None else evidence_path
    gate = RequestGate("SEC statement downloads stopped after SEC denied access")
    checkpoint = Lock()

    def download(url, previous):
        if previous and previous["url"] == url:
            try:
                verify_reference(previous)
                return previous
            except (OSError, ValueError):
                pass
        return gate.fetch(url)

    def download_filing(source):
        cik, accession = source
        key = cik + ":" + accession
        old = evidence.get(key, {}).copy()
        base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"
        try:
            old["summary"] = download(base + "FilingSummary.xml", old.get("summary"))
            summary = verify_reference(old["summary"]).read_bytes()
            if statement_selector is None:
                files = income_statement_files(summary)
            else:
                files = statement_selector(summary, cik)
            for filename in files:
                old[filename] = download(base + filename, old.get(filename))
        except (ValueError, ET.ParseError) as exc:
            if gate.stopped.is_set():
                raise
            old["download_issue"] = str(exc)
        with checkpoint:
            evidence[key] = old
            # Windows file watchers can briefly hold the published JSON during replacement.
            for attempt in range(4):
                try:
                    write_json(output_path, evidence)
                    break
                except PermissionError:
                    if attempt == 3:
                        raise
                    sleep(0.1 * (attempt + 1))

    print(
        f"SEC statement evidence: {len(jobs)} filings to check (existing cache is reused)",
        flush=True,
    )
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(download_filing, source) for source in sorted(jobs)]
        try:
            for completed, future in enumerate(as_completed(futures), 1):
                future.result()
                if completed % 25 == 0 or completed == len(jobs):
                    print(
                        f"SEC statement evidence: {completed}/{len(jobs)} filings cached",
                        flush=True,
                    )
        except Exception:
            gate.stopped.set()
            for future in futures:
                future.cancel()
            raise


def issuer_income_files(summary, cik):
    """Do not confuse a joint filer's parent statement with a subsidiary statement."""
    candidates = income_statement_files(summary)
    names = {
        "0000004904": {"consolidated statements of income"},  # AEP
        "0001032208": {"consolidated statements of operations"},  # SRE
        SOUTHERN_COMPANY_CIK: {"consolidated statements of income - southern"},
    }
    if cik not in names:
        return candidates
    reports = list(ET.fromstring(summary).iter("Report"))
    allowed = names[cik]
    if cik == SOUTHERN_COMPANY_CIK and not any(
        (r.findtext("ShortName") or "").lower() in allowed for r in reports
    ):
        allowed = {"consolidated statements of income"}
    return [
        r.findtext("HtmlFileName")
        for r in reports
        if (r.findtext("ShortName") or "").lower() in allowed
        and r.findtext("HtmlFileName") in candidates
    ]
