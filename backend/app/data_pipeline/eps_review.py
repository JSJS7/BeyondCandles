"""Reproduce missing EPS from verified income statements and exact SEC source facts."""

import io
import json
import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from html import escape
from typing import cast

from app.annual_financials import ANNUAL_REPORT_FORMS, annual_periods
from app.data_pipeline.equity_exceptions import verify_original_position
from app.data_pipeline.sec_cache import CACHE, cache_instance, cached, verify_reference
from app.data_pipeline.sec_catalogue import identifiers, load_all_sec
from app.data_pipeline.sec_facts import (
    ISO4217,
    WINDOW_END,
    WINDOW_START,
    XBRLDI,
    XBRLI,
    XSI,
    extract_facts,
    period_kind,
)
from app.data_pipeline.sec_history import HISTORY_INDEX, prepare_company_facts
from app.data_pipeline.sec_statements import (
    StatementRows,
    matches_rendered_value,
    statement_total,
)
from app.data_pipeline.source_files import SELECTION, read_json, sha256, write_json
from app.eps import (
    BASIC_TAG,
    COMBINED_TAG,
    CONTINUING_TAG,
    DILUTED_TAG,
    RULES_PATH,
    UNIT_TAG,
    eps_rules,
)
from app.fact_identity import fact_identity, variants_fingerprint
from app.fiscal_periods import canonical_period, fiscal_rules, period_key
from app.growth import EPS_REPORT_COLUMN_METRIC
from app.issuers import AXON_CIK, BERKSHIRE_HATHAWAY_CIK, KKR_CIK
from app.revenue import revenue_rules

EVIDENCE_INDEX = CACHE / "eps-evidence-index.json"
FACTS_INDEX = CACHE / "eps-facts-index.json"
TAGS = (DILUTED_TAG, COMBINED_TAG, CONTINUING_TAG, UNIT_TAG, BASIC_TAG)
# These are identities of the selected security, not a preference for a numeric EPS value.
CLASS_MEMBERS = {
    # GOOGL
    "0001652044": {
        "us-gaap:CommonClassAMember",
        "goog:CommonClassAandCommonClassBMember",
    },
    "0001403161": {"us-gaap:CommonClassAMember"},  # V
    # KKR
    "0001404912": {
        "us-gaap:CommonStockMember",
        "us-gaap:CommonUnitsMember",
        "us-gaap:CommonClassAMember",
    },
    "0001067983": {"brka:EquivalentClassBMember"},  # BRK-B
}
CLASS_LABELS = {
    # GOOGL
    "0001652044": {
        "Class A and Class B Common Stock",
        "Class A Common Stock",
        # The 10-Ks for 2015 and 2016 name the same member with this label.
        "Common Class A and Common Class B",
    },
    "0001403161": {"Class A common stock", "Class A Common Stock"},  # V
    "0001404912": {"Common Stock", "Common Units", "Class A Common Stock"},  # KKR
    "0001067983": {"Equivalent Class B [Member]"},  # BRK-B
}
# Reviewed issuers whose face statements sometimes use a continuing concept for a net EPS row.
# A period is approved only after matching its net-income heading and original numeric fact.
NET_ROW_ALIASES = {
    "0000006281",  # ADI
    "0000004962",  # AXP
    "0001163165",  # COP
    "0000831259",  # FCX
    "0000865752",  # MNST
}
# Reviewed periods whose only diluted EPS row carries a continuing-operations label and
# concept while the company had no discontinued operations: net income equals income
# from continuing operations in the original statement, so the row is the net EPS. The
# row is still rejected when the statement shows any discontinued amount.
CONTINUING_ROW_IS_NET = {
    ("0000831259", date(2022, 12, 31)),  # FCX
    ("0000831259", date(2023, 12, 31)),
    ("0000831259", date(2024, 12, 31)),
    ("0000006281", date(2015, 10, 31)),  # ADI
    ("0000006281", date(2016, 10, 29)),
    ("0000753308", date(2016, 12, 31)),  # NEE
    ("0000732717", date(2016, 12, 31)),  # AT&T
}


def parse_with_scopes(body):
    """Parse an instance and keep the namespace prefixes in scope at every element.

    Some filing agents redeclare the default namespace on each dimension member
    (xmlns="http://xbrl.org/2006/xbrldi"). A single document-wide prefix map would let
    that later declaration hide xbrli for an unprefixed unit measure such as "shares".
    """
    scopes = {}
    stack = [{}]
    declared = {}
    root = None
    events = ("start-ns", "start", "end")
    for event, item in ET.iterparse(io.BytesIO(body), events=events):
        if event == "start-ns":
            prefix, uri = item
            declared[prefix] = uri
        elif event == "start":
            scope = {**stack[-1], **declared} if declared else stack[-1]
            declared = {}
            stack.append(scope)
            scopes[item] = scope
            if root is None:
                root = item
        else:
            stack.pop()
    if root is None:
        raise ValueError("The XBRL instance has no root element")
    return root, scopes


def instance_eps(body, cik, metadata, *, reviewed_revision=False):
    """Accept USD per share and only the reviewed class; reject other dimensions and entities."""
    root, scopes = parse_with_scopes(body)
    namespaces = scopes[root]
    contexts = {}
    for context in root.findall(XBRLI + "context"):
        identifier = context.findtext(XBRLI + "entity/" + XBRLI + "identifier", "")
        if (
            identifier.strip().zfill(10) != cik
            or context.find(XBRLI + "scenario") is not None
        ):
            continue
        if context.find(".//" + XBRLDI + "typedMember") is not None:
            continue
        members = context.findall(".//" + XBRLDI + "explicitMember")
        # AXON's consolidated revision row has a misleading product dimension.
        # This approval cannot transfer to another issuer, filing, column or period.
        revision_context = (
            reviewed_revision
            and cik == AXON_CIK
            and metadata["accession"] == "0001069183-24-000061"
            and metadata["filed"] == date(2024, 11, 8)
            and metadata["form"] == "10-Q"
            and context.get("id") == "c-570"
            and namespaces.get("srt") == "http://fasb.org/srt/2024"
            and len(members) == 1
            and members[0].get("dimension") == "srt:ProductOrServiceAxis"
            and (members[0].text or "").strip() == "us-gaap:ProductMember"
        )
        if members and not revision_context:
            if (
                len(members) != 1
                or members[0].get("dimension") != "us-gaap:StatementClassOfStockAxis"
            ):
                continue
            if (members[0].text or "").strip() not in CLASS_MEMBERS.get(cik, set()):
                continue
        elif cik in CLASS_MEMBERS and not (
            cik == KKR_CIK
            and context.findtext(XBRLI + "period/" + XBRLI + "endDate", "9999")
            <= "2018-06-30"
        ):
            # KKR's pre-conversion common-unit total has no stock-class dimension.
            continue
        start = context.findtext(XBRLI + "period/" + XBRLI + "startDate")
        end = context.findtext(XBRLI + "period/" + XBRLI + "endDate")
        if not start or not end:
            continue
        start, end = date.fromisoformat(start), date.fromisoformat(end)
        if revision_context and (start, end) != (date(2021, 1, 1), date(2021, 12, 31)):
            continue
        if WINDOW_START <= end <= WINDOW_END and period_kind(start, end) == "annual":
            contexts[context.attrib["id"]] = (start, end)

    units = set()
    for unit in root.findall(XBRLI + "unit"):
        numerator = unit.findall(
            XBRLI + "divide/" + XBRLI + "unitNumerator/" + XBRLI + "measure"
        )
        denominator = unit.findall(
            XBRLI + "divide/" + XBRLI + "unitDenominator/" + XBRLI + "measure"
        )
        if len(numerator) != 1 or len(denominator) != 1:
            continue
        top = (numerator[0].text or "").split(":")
        bottom = (denominator[0].text or "").split(":")
        if len(top) == 1:
            top = ["", top[0]]
        if len(bottom) == 1:
            bottom = ["", bottom[0]]
        if len(top) != 2 or len(bottom) != 2:
            continue
        # Each measure's prefix is resolved where it is written, not document-wide.
        top_namespaces = scopes[numerator[0]]
        bottom_namespaces = scopes[denominator[0]]
        if (
            top[1] == "USD"
            and top_namespaces.get(top[0]) == ISO4217
            and bottom[1] == "shares"
            and bottom_namespaces.get(bottom[0]) == XBRLI[1:-1]
        ):
            units.add(unit.attrib["id"])

    result = {}
    for element in root:
        match = re.fullmatch(r"\{http://fasb[.]org/us-gaap/[^}]+\}(.+)", element.tag)
        if not match or match.group(1) not in TAGS:
            continue
        context = contexts.get(element.get("contextRef"))
        if (
            context is None
            or element.get("unitRef") not in units
            or element.get(XSI + "nil") in ("true", "1")
        ):
            continue
        value = Decimal((element.text or "").strip())
        if (
            not value.is_finite()
            or abs(value) >= Decimal("1e28")
            or cast(int, value.as_tuple().exponent) < -10
        ):
            raise ValueError("Original EPS exceeds the supported numeric range")
        start, end = context
        tag = match.group(1)
        fact = dict(
            metadata,
            source_cik=cik,
            metric="eps_diluted",
            taxonomy="us-gaap",
            tag=tag,
            unit="USD/shares",
            value=value,
            period_start=start,
            period_end=end,
            period_kind="annual",
        )
        key = (tag, start, end)
        if key in result and result[key]["value"] != value:
            raise ValueError("Conflicting EPS for the approved share class")
        result[key] = fact
    return list(result.values())


def eps_position(html, cik, end, class_labels=None):
    """Identify net EPS and its basis in the face statement, preserving the annual column.

    class_labels replaces the approved share-class section, e.g. to read Berkshire's
    Class A row as a cross-check of a stated Class B amount.
    """
    if class_labels is None:
        class_labels = CLASS_LABELS.get(cik, set())
    parser = StatementRows()
    parser.feed(html)
    headers = []
    candidates = []
    active = cik not in CLASS_LABELS or cik == KKR_CIK
    section = ""
    eps_rows = []
    has_net_income = False
    reviewed_continuing_period = (cik, end) in CONTINUING_ROW_IS_NET
    discontinued_amount = False
    for row in parser.rows:
        cells = row["cells"]
        if not cells:
            continue
        if row["header"]:
            headers.append(row)
            continue
        axes = [tag for _, tag in row["tags"] if tag.endswith("Axis")]
        if axes:
            if axes != ["StatementClassOfStockAxis"]:
                break
            active = cells[0] in class_labels
            section = ""
            continue
        if not active:
            continue
        has_net_income |= any(
            tag
            in (
                "NetIncomeLoss",
                "ProfitLoss",
                "NetIncomeLossAvailableToCommonStockholdersBasic",
            )
            for _, tag in row["tags"]
        )
        if any(
            tag.endswith("Abstract") and ("PerShare" in tag or "PerUnit" in tag)
            for _, tag in row["tags"]
        ):
            section = cells[0]
        if any("Discontinued" in tag and ("Per" in tag) for _, tag in row["tags"]):
            eps_rows.append(("Discontinued", cells[0]))
        has_discontinued_tag = any("Discontinued" in tag for _, tag in row["tags"])
        if has_discontinued_tag and any(
            re.search(r"[1-9]", cell) for cell in cells[1:]
        ):
            discontinued_amount = True
        matching = [
            tag
            for taxonomy, tag in row["tags"]
            if taxonomy == "us-gaap" and tag in TAGS
        ]
        if not matching:
            continue
        tag = matching[0]
        eps_rows.append((tag, cells[0]))
        full_label = (section + " " + cells[0]).lower()
        if (
            "cents" in full_label
            or "discontinued" in full_label
            or "continuing" in section.lower()
        ):
            continue
        # The reviewed exception covers an earnings-per-share row of the whole company.
        continuing_as_net = (
            reviewed_continuing_period
            and tag == CONTINUING_TAG
            and ("net income" in full_label or "earnings" in full_label)
        )
        if "continuing" in full_label and not continuing_as_net:
            continue
        if (
            tag == CONTINUING_TAG
            and cik not in NET_ROW_ALIASES
            and not continuing_as_net
        ):
            continue
        both = "basic" in full_label and "diluted" in full_label
        if tag == BASIC_TAG and not both and cik != BERKSHIRE_HATHAWAY_CIK:
            continue
        fragments = []
        for source_row in headers + [row]:
            cell_tag = "th" if source_row["header"] else "td"
            rendered = []
            for index, (cell, span) in enumerate(
                zip(source_row["cells"], source_row["spans"], strict=True)
            ):
                text = escape(cell)
                if source_row is row and index == 0:
                    text = f'<a onclick="defref_us-gaap_{tag}">{text}</a>'
                rendered.append(f'<{cell_tag} colspan="{span}">{text}</{cell_tag}>')
            fragments.append("<tr>" + "".join(rendered) + "</tr>")
        try:
            parsed = statement_total(
                '<table class="report">' + "".join(fragments) + "</table>",
                end,
                concept=tag,
                stop_at_costs=False,
                per_share=True,
            )
        except ValueError:
            continue
        candidates.append((tag, parsed, both, continuing_as_net))
    # A continuing concept cannot override separately reported discontinued/total EPS.
    if any("Discontinued" in tag for tag, _ in eps_rows):
        candidates = [
            candidate for candidate in candidates if candidate[0] != CONTINUING_TAG
        ]
    # A reviewed continuing row stands for net EPS only without discontinued operations.
    if discontinued_amount:
        candidates = [candidate for candidate in candidates if not candidate[3]]
    if any(candidate[0] in (DILUTED_TAG, COMBINED_TAG) for candidate in candidates):
        candidates = [
            candidate
            for candidate in candidates
            if candidate[0] in (DILUTED_TAG, COMBINED_TAG)
        ]
    if len(candidates) != 1:
        raise ValueError("No unique net diluted EPS row for the selected share class")
    tag, parsed, both, continuing_as_net = candidates[0]
    # AT&T tags its net income row itself with a continuing concept; the reviewed
    # period has no discontinued amount, checked above.
    if tag == CONTINUING_TAG and not has_net_income and not continuing_as_net:
        raise ValueError(
            "Continuing EPS has no confirmed net-income face-statement context"
        )
    note = "Reported diluted net EPS as printed in the filing's statement; share-count normalization is applied separately."
    status = "ready"
    parsed["eps_basis"] = "diluted"
    if tag == CONTINUING_TAG:
        note += " This issuer uses a continuing-operations concept for its sole diluted net-income row in this reviewed filing."
    if tag in (COMBINED_TAG, BASIC_TAG) and both:
        note += (
            " The statement explicitly identifies the amount as both basic and diluted."
        )
    elif tag == BASIC_TAG:
        parsed["eps_basis"] = "basic"
        note = (
            "Reported basic net EPS for Berkshire Class B, used because verified diluted EPS "
            "is unavailable. This is basic EPS, not a claim of diluted equivalence."
        )
    if cik in CLASS_LABELS:
        note += (
            " The source is restricted to the selected security's approved share class."
        )
    if tag == UNIT_TAG:
        note += " KKR's historical figure is per common partnership unit, before its corporate conversion."
    return tag, parsed, status, note


def json_fact(fact):
    return {
        key: str(value) if isinstance(value, (date, Decimal)) else value
        for key, value in fact.items()
    }


def source_fact(record):
    """Reparse the pinned source; never import a manually copied HTML amount."""
    expected = record["fact"]
    if (
        expected["tag"] not in TAGS
        or expected["metric"] != "eps_diluted"
        or expected["unit"] != "USD/shares"
        or record["source_kind"] not in ("companyfacts", "instance")
    ):
        raise ValueError("Unapproved supplemental EPS definition")
    cik = expected["source_cik"]
    if record["source_kind"] == "companyfacts":
        body = json.loads(
            verify_reference(record["source"]).read_text(encoding="utf-8"),
            parse_float=Decimal,
        )
        if str(body["cik"]).zfill(10) != cik:
            raise ValueError("EPS Companyfacts CIK mismatch")
        facts, _ = extract_facts(body, metrics={"eps_diluted": (expected["tag"],)})
        facts = [dict(fact, source_cik=cik) for fact in facts]
    else:
        metadata = {
            key: expected[key] for key in ("accession", "form", "fiscal_period")
        }
        metadata["filed"] = date.fromisoformat(expected["filed"])
        facts = instance_eps(
            verify_reference(record["source"]).read_bytes(),
            cik,
            metadata,
            reviewed_revision=record.get("reviewed_revision", False),
        )
    matches = [fact for fact in facts if json_fact(fact) == expected]
    if len(matches) != 1:
        raise ValueError("Reviewed EPS fact changed or cannot be reproduced")
    return matches[0]


def reviewed_eps_records():
    """The reviewed EPS additions of the EPS facts index; none before review-eps ran."""
    if not FACTS_INDEX.exists():
        return []
    index = read_json(FACTS_INDEX)
    if index["selection_sha256"] != sha256(SELECTION):
        raise ValueError("EPS facts use a different company selection")
    return list(index["periods"].values())


def supplemental_eps(ciks):
    """Rebuild only reviewed EPS additions offline, retaining their original concepts and dates."""
    return [
        source_fact(record)
        for record in reviewed_eps_records()
        if record["fact"]["source_cik"] in ciks
    ]


def report_column_eps(sources, records, reviews):
    """Every year's EPS as the annual reports behind the reviewed EPS state it (N117).

    Where EPS has another tag than the diluted one or is read from a report's instance,
    the selection keeps one reviewed fact per year, from the latest report stating it,
    so no stored report states two years and growth stays empty. These facts repeat the
    columns of each annual report: for a reviewed companyfacts tag from every report,
    and for an instance from each instance that the EPS index (`records`) or the
    version reviews (`reviews`) pinned, under its reviewed tag. They get a metric of
    their own, which only growth reads. `sources` are (cik, companyfacts body) of the
    company and its predecessors.
    """
    ciks = {cik for cik, _ in sources}
    companyfacts_tags = defaultdict(set)
    instances = {}

    def add_instance(reference, fact):
        key = (reference["sha256"], fact["source_cik"], fact["accession"])
        if key not in instances:
            metadata = {
                "accession": fact["accession"],
                "filed": date.fromisoformat(fact["filed"]),
                "form": fact["form"],
                "fiscal_period": None,
            }
            instances[key] = (reference, fact["source_cik"], metadata, set())
        instances[key][3].add(fact["tag"])

    for record in records:
        fact = record["fact"]
        if fact["source_cik"] not in ciks or fact["form"] not in ANNUAL_REPORT_FORMS:
            continue
        if record["source_kind"] == "companyfacts":
            companyfacts_tags[fact["source_cik"]].add(fact["tag"])
        else:
            add_instance(record["source"], fact)
    for key, review in reviews.items():
        if key.split(":")[1] != "eps_diluted":
            continue
        for component in review["components"]:
            fact = component["fact"]
            if "instance" not in component or fact["source_cik"] not in ciks:
                continue
            if fact["form"] not in ANNUAL_REPORT_FORMS:
                continue
            add_instance(component["instance"], fact)

    kept = {}

    def keep(fact):
        key = (
            fact["source_cik"],
            fact["tag"],
            fact["period_start"],
            fact["period_end"],
            fact["accession"],
        )
        earlier = kept.get(key)
        if earlier is not None and earlier["value"] != fact["value"]:
            raise ValueError(f"Conflicting EPS inside one annual report: {key}")
        if earlier is None:
            kept[key] = fact

    for cik, body in sources:
        tags = companyfacts_tags.get(cik)
        if not tags:
            continue
        facts, _ = extract_facts(body, metrics={"eps_diluted": tuple(sorted(tags))})
        for fact in facts:
            if fact["form"] in ANNUAL_REPORT_FORMS and fact["period_kind"] == "annual":
                keep(dict(fact, source_cik=cik))
    for reference, cik, metadata, tags in instances.values():
        body = verify_reference(reference).read_bytes()
        for fact in instance_eps(body, cik, metadata):
            if fact["tag"] in tags:
                keep(fact)
    ordered = sorted(kept.items(), key=lambda item: tuple(map(str, item[0])))
    return [dict(fact, metric=EPS_REPORT_COLUMN_METRIC) for _, fact in ordered]


AXON_REVISION_KEY = "0001069183:2021-01-01:2021-12-31"


def review_axon_revision(facts, evidence, fetch=False):
    """Reproduce the revised full-year EPS from its original note and exact XBRL context."""
    cik, accession = AXON_CIK, "0001069183-24-000061"
    source_key = cik + ":" + accession
    entry = evidence.setdefault(source_key, {})
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"
    if fetch:
        entry["summary"] = cached(
            base + "FilingSummary.xml", entry.get("summary"), json_response=False
        )
        entry["revision"] = cached(
            base + "R26.htm", entry.get("revision"), json_response=False
        )
        cache_instance(cik, accession, entry)
    position = {
        "row_label": "net income per common and common equivalent shares diluted",
        "header_terms": [
            "Year Ended December 31, 2021",
            "As Reported",
            "Revision",
            "As Revised",
        ],
        "row_numbers": ["-0.91", "0.06", "-0.85"],
        "value_column": 2,
        "scale": 1,
        "value": "-0.85",
    }
    shown = verify_original_position(
        verify_reference(entry["revision"]).read_text(encoding="utf-8"),
        position,
    )
    metadata = {
        "accession": accession,
        "filed": date(2024, 11, 8),
        "form": "10-Q",
        "fiscal_period": "Q3",
    }
    candidates = instance_eps(
        verify_reference(entry["instance"]).read_bytes(),
        cik,
        metadata,
        reviewed_revision=True,
    )
    matching = [
        fact
        for fact in candidates
        if fact["tag"] == DILUTED_TAG
        and fact["period_start"] == date(2021, 1, 1)
        and fact["period_end"] == date(2021, 12, 31)
    ]
    if len(matching) != 1 or matching[0]["value"] != shown:
        raise ValueError("AXON's revised EPS note and original XBRL disagree")
    fact = matching[0]
    if any(
        old["metric"] == "eps_diluted"
        and old["source_cik"] == cik
        and old["period_start"] == fact["period_start"]
        and old["period_end"] == fact["period_end"]
        and old["filed"] > fact["filed"]
        for old in facts
    ):
        raise ValueError("A newer AXON EPS filing requires a new revision review")
    record = {
        "source_kind": "instance",
        "source": entry["instance"],
        "fact": json_fact(fact),
        "reviewed_revision": True,
    }
    source_fact(record)
    updated = list(facts)
    if not any(
        fact_identity(old) == fact_identity(fact)
        for old in facts
        if old["metric"] == "eps_diluted"
    ):
        updated.append(dict(fact, history_eligible=True))
    period = next(
        p
        for p in annual_periods(updated)
        if p.period_start == fact["period_start"] and p.period_end == fact["period_end"]
    )
    variants = [
        v.model_copy(
            update={
                "statement_url": None,
                "statement_label": None,
                "statement_column": None,
            }
        )
        for v in period.metrics["eps_diluted"].variants
    ]
    rule = {
        "ticker": "AXON",
        "status": "ready",
        "eps_basis": "diluted",
        "observed_sha256": variants_fingerprint(variants),
        "fact": fact_identity(fact),
        "note": "Full-year diluted EPS revised from -0.91 to -0.85 in the 2024 Q3 note. The original revision column and XBRL context are verified; this is consolidated net EPS despite the misleading product dimension.",
        "statement": entry["revision"],
        "summary": entry["summary"],
        "label": "Net income per common and common equivalent shares - Diluted",
        "column": "Year ended 2021-12-31; As Revised; USD per share",
        "source": entry["instance"],
    }
    return rule, record


@dataclass
class ExceptionRow:
    """What the review found for one period: the source fact of its statement row."""

    fact: dict
    # The supplement record: where the fact was read (companyfacts or the instance).
    record: dict
    # The row on the income statement, with its label and EPS basis.
    position: dict
    status: str
    note: str
    statement: dict
    summary: dict
    source: dict


def instance_candidates(
    cik,
    accession,
    tag,
    period,
    *,
    source_rule,
    cached_entry,
    facts,
    evidence,
    calendar,
    fetch,
):
    """The EPS facts of the filing's original XBRL instance for the reviewed row.

    Used when companyfacts lacks the fact or the company reports EPS per share class.
    The filing's form and fiscal period come from its stored facts, amendments included.
    """
    if "instance" not in cached_entry and not fetch:
        raise ValueError(
            "Original class-specific EPS instance is not cached; use --fetch"
        )
    if fetch:
        cache_instance(cik, accession, cached_entry)
        write_json(EVIDENCE_INDEX, evidence)
    metadata = {
        "accession": accession,
        "filed": date.fromisoformat(source_rule["filed"]),
        "form": "10-K",
        "fiscal_period": "FY",
    }
    filing_facts = [
        fact
        for fact in facts
        if fact["source_cik"] == cik and fact["accession"] == accession
    ]
    if not filing_facts:
        raise ValueError("EPS source filing metadata is unavailable")
    metadata["form"] = filing_facts[0]["form"]
    metadata["fiscal_period"] = filing_facts[0].get("fiscal_period")
    return [
        fact
        for fact in instance_eps(
            verify_reference(cached_entry["instance"]).read_bytes(),
            cik,
            metadata,
        )
        if fact["tag"] == tag and canonical_period(fact, calendar) == period
    ]


def exception_source(
    entry, body, facts, cik, start, end, source_rule, evidence, calendar, fetch
):
    """Find a period's EPS row on its verified income statement and the one source fact
    with that value. Raises ValueError or KeyError when the period stays unresolved.

    The statement is the latest income statement verified by the revenue review, not an
    arbitrary EPS note or segment table.
    """
    statement_ref = source_rule["evidence"]
    summary_ref = source_rule["summary"]
    html = verify_reference(statement_ref).read_text(encoding="utf-8")
    tag, position, status, note = eps_position(html, cik, end)
    accession = source_rule["accession"]
    source_key = cik + ":" + accession
    cached_entry = evidence.setdefault(source_key, {})
    cached_entry.update(summary=summary_ref, statement=statement_ref)
    if cik != entry["cik"]:
        raise ValueError(
            "Exceptional predecessor EPS needs a separately reviewed source"
        )
    candidates, _ = extract_facts(body, metrics={"eps_diluted": (tag,)})
    candidates = [
        dict(fact, source_cik=cik)
        for fact in candidates
        if fact["accession"] == accession
        and canonical_period(dict(fact, source_cik=cik), calendar) == (start, end)
    ]
    source = entry["facts"]
    source_kind = "companyfacts"
    if not candidates or cik in CLASS_MEMBERS:
        candidates = instance_candidates(
            cik,
            accession,
            tag,
            (start, end),
            source_rule=source_rule,
            cached_entry=cached_entry,
            facts=facts,
            evidence=evidence,
            calendar=calendar,
            fetch=fetch,
        )
        source = cached_entry["instance"]
        source_kind = "instance"
    matching = [
        fact
        for fact in candidates
        if matches_rendered_value(position, fact["value"], end)
    ]
    if len(matching) != 1:
        raise ValueError(
            "EPS source fact does not match the unique annual statement value"
        )
    fact = matching[0]
    record = {
        "source_kind": source_kind,
        "source": source,
        "fact": json_fact(fact),
    }
    source_fact(record)
    return ExceptionRow(
        fact=fact,
        record=record,
        position=position,
        status=status,
        note=note,
        statement=statement_ref,
        summary=summary_ref,
        source=source,
    )


def exception_rule(ticker, facts, start, end, found):
    """The approval of a period's EPS: the selected fact, pinned to the period's variants
    as the annual table lists them with that fact."""
    updated_facts = list(facts)
    fact = found.fact
    identity = fact_identity(fact)
    if not any(
        fact_identity(existing_fact) == identity
        for existing_fact in facts
        if existing_fact["metric"] == "eps_diluted"
    ):
        updated_facts.append(dict(fact, history_eligible=True))
    updated_period = next(
        candidate
        for candidate in annual_periods(updated_facts)
        if candidate.period_start == start and candidate.period_end == end
    )
    variants = [
        variant.model_copy(
            update={
                "statement_url": None,
                "statement_label": None,
                "statement_column": None,
            }
        )
        for variant in updated_period.metrics["eps_diluted"].variants
    ]
    return {
        "ticker": ticker,
        "status": found.status,
        "eps_basis": found.position["eps_basis"],
        "observed_sha256": variants_fingerprint(variants),
        "fact": identity,
        "note": found.note,
        "statement": found.statement,
        "summary": found.summary,
        "label": found.position["label"],
        "column": f"12 months ended {end}; USD per share; selected security class",
        "source": found.source,
    }


def review_eps(fetch=False):
    """Review missing/exceptional periods; standard diluted EPS remains an explicit standard concept."""
    issuers = identifiers()
    history = read_json(HISTORY_INDEX) if HISTORY_INDEX.exists() else {"issuers": {}}
    revenue = revenue_rules()
    evidence = read_json(EVIDENCE_INDEX) if EVIDENCE_INDEX.exists() else {}
    # A first review starts without approvals; the application itself requires the file.
    existing = eps_rules() if RULES_PATH.exists() else {}
    calendar = fiscal_rules()
    policy = {
        "version": 1,
        "selection_sha256": sha256(SELECTION),
        "periods": {},
        "unresolved": {},
    }
    supplement = {"version": 1, "selection_sha256": sha256(SELECTION), "periods": {}}
    counts = Counter()
    _, companies = load_all_sec()
    for ticker, (entry, body) in companies:
        facts = prepare_company_facts(
            entry, body, issuers[ticker].get("history"), history
        )
        periods = annual_periods(facts)
        for period in periods:
            start, end = period.period_start, period.period_end
            cell = period.metrics["eps_diluted"]
            counts["periods"] += 1
            ciks = {
                fact["source_cik"]
                for fact in facts
                if fact["history_eligible"]
                and fact["period_kind"] == "annual"
                and canonical_period(fact, calendar) == (start, end)
            }
            if len(ciks) != 1:
                raise ValueError(f"EPS issuer overlap: {ticker}:{end}")
            cik = next(iter(ciks))
            key = period_key(cik, start, end)
            if (
                cell.status == "ready"
                and key not in existing
                and key != AXON_REVISION_KEY
            ):
                counts["standard_ready"] += 1
                counts["diluted"] += 1
                continue
            try:
                if key == AXON_REVISION_KEY:
                    rule, record = review_axon_revision(facts, evidence, fetch)
                    policy["periods"][key] = rule
                    supplement["periods"][key] = record
                    counts["ready"] += 1
                    counts["diluted"] += 1
                    counts["exception_periods"] += 1
                    continue
                found = exception_source(
                    entry,
                    body,
                    facts,
                    cik,
                    start,
                    end,
                    revenue[key],
                    evidence,
                    calendar,
                    fetch,
                )
                supplement["periods"][key] = found.record
                rule = exception_rule(ticker, facts, start, end, found)
                policy["periods"][key] = rule
                counts[rule["status"]] += 1
                counts[rule["eps_basis"]] += 1
                counts["exception_periods"] += 1
            except (ValueError, KeyError) as exc:
                policy["unresolved"][key] = {"ticker": ticker, "reason": str(exc)}
                counts["unresolved"] += 1
        if any(
            company_key.startswith(entry["cik"] + ":")
            for company_key in policy["periods"]
        ) or ticker in {issue["ticker"] for issue in policy["unresolved"].values()}:
            print(
                f"EPS review: {ticker}; {counts['exception_periods']} reviewed exceptions, {counts['unresolved']} unresolved so far",
                flush=True,
            )
    write_json(EVIDENCE_INDEX, evidence)
    write_json(FACTS_INDEX, supplement)
    write_json(RULES_PATH, policy)
    return {
        "status": "completed_with_gaps" if policy["unresolved"] else "reviewed",
        **counts,
        "issues": policy["unresolved"],
    }
