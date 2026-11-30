"""Review annual parent equity against pinned SEC balance/equity statements."""

import re
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal
from threading import Lock
from typing import Any

from app.annual_financials import ANNUAL_REPORT_FORMS, annual_periods
from app.data_pipeline.equity_exceptions import reviewed_nci_controls
from app.data_pipeline.equity_facts import instant_equity_positions
from app.data_pipeline.income_statements import EVIDENCE_INDEX as INCOME_EVIDENCE
from app.data_pipeline.sec_cache import (
    CACHE,
    RequestGate,
    SecAccessDenied,
    cache_instance,
    verify_reference,
)
from app.data_pipeline.sec_catalogue import identifiers, load_all_sec
from app.data_pipeline.sec_history import (
    HISTORY_INDEX,
    prepare_company_facts,
)
from app.data_pipeline.sec_statements import (
    StatementRows,
    displayed_amount,
    expand_columns,
    header_date,
    normalized_label,
    stated_dollar_scale,
)
from app.data_pipeline.source_files import (
    ROOT,
    SELECTION,
    read_json,
    sha256,
    write_json,
)
from app.equity import HISTORY_FALLBACKS, RULES_PATH
from app.fact_identity import fact_identity, period_issuer, variants_fingerprint
from app.fiscal_periods import canonical_period, fiscal_rules

EVIDENCE_INDEX = CACHE / "equity-evidence-index.json"
COMPONENT_TAGS = (
    "MinorityInterest",
    "NonredeemableNoncontrollingInterest",
    "MinorityInterestInOperatingPartnerships",
)
PARENT_TAGS = ("StockholdersEquity", "PartnersCapital")
GROUP_TAG = "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"
# These precise historical facts are not whole-equity balances. All originals remain stored.
REJECTED_FACTS = {
    # ADP
    ("0000008670", "2018-06-30", "0000008670-21-000027", GROUP_TAG): "-679800000",
    ("0000008670", "2019-06-30", "0000008670-21-000027", GROUP_TAG): "-257300000",
    # ALL
    ("0000899051", "2020-12-31", "0000899051-24-000013", GROUP_TAG): "-298000000",
}


def statement_files(summary, kind):
    """Use face statements, excluding notes and parenthetical disclosures."""
    files = []
    for report in ET.fromstring(summary).iter("Report"):
        name = (report.findtext("ShortName") or "").lower()
        category = report.findtext("MenuCategory")
        if kind == "scope":
            if category == "Tables" and any(
                term in name
                for term in (
                    "changes in equity",
                    "total equity",
                    "stockholders",
                    "shareholders",
                )
            ):
                filename = report.findtext("HtmlFileName") or ""
                if re.fullmatch(r"R\d+[.]htm", filename):
                    files.append(filename)
            continue
        statement = category == "Statements"
        if category in (None, "", "Uncategorized"):
            statement = " - Statement - " in (report.findtext("LongName") or "")
        if not statement or "parenthetical" in name:
            continue
        balance = any(
            term in name
            for term in ("balance", "financial position", "financial condition")
        )
        equity = any(
            term in name
            for term in (
                "equity",
                "equities",
                "stockholder",
                "shareholder",
                "shareowner",
                "partners' capital",
            )
        )
        if (kind == "balance" and not balance) or (
            kind == "equity" and (not equity or balance)
        ):
            continue
        filename = report.findtext("HtmlFileName") or ""
        if re.fullmatch(r"R\d+[.]htm", filename):
            files.append(filename)
    return files


def cache_evidence(jobs, evidence):
    """Fetch four filings concurrently, with a shared four-requests/second limit."""
    previous_income = read_json(INCOME_EVIDENCE) if INCOME_EVIDENCE.exists() else {}
    gate = RequestGate("SEC downloads stopped after an access denial")
    checkpoint = Lock()

    def download(url, previous):
        if previous and previous.get("url") == url:
            try:
                verify_reference(previous)
                return previous
            except (OSError, ValueError):
                pass
        return gate.fetch(url)

    def filing(job):
        source, kind = job
        cik, accession = source.split(":")
        entry = evidence.get(source, {}).copy()
        income = previous_income.get(source, {})
        base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"
        try:
            entry["summary"] = download(
                base + "FilingSummary.xml", entry.get("summary", income.get("summary"))
            )
            summary = verify_reference(entry["summary"]).read_bytes()
            if kind == "instance":
                gate.run_alone(
                    lambda: cache_instance(cik, accession, entry), interval=0.5
                )
                files = []
            else:
                files = statement_files(summary, kind)
                entry[kind + "_files"] = files
            for filename in files:
                entry[filename] = download(
                    base + filename, entry.get(filename, income.get(filename))
                )
            entry.pop("download_issue", None)
        except (ValueError, ET.ParseError) as exc:
            if isinstance(exc, SecAccessDenied):
                gate.stopped.set()
            if gate.stopped.is_set():
                raise
            entry["download_issue"] = str(exc)
        with checkpoint:
            evidence[source] = {**evidence.get(source, {}), **entry}

    print(
        f"Equity evidence: {len(jobs)} filing/statement groups (verified cache is reused)",
        flush=True,
    )
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(filing, job) for job in sorted(jobs)]
        try:
            for done, future in enumerate(as_completed(futures), 1):
                future.result()
                if done % 25 == 0 or done == len(jobs):
                    with checkpoint:
                        write_json(EVIDENCE_INDEX, {"version": 1, "filings": evidence})
                    print(f"Equity evidence: {done}/{len(jobs)}", flush=True)
        except Exception:
            gate.stopped.set()
            for future in futures:
                future.cancel()
            write_json(EVIDENCE_INDEX, {"version": 1, "filings": evidence})
            raise


def numeric(text, scale):
    """A scaled cell amount; a lone dash is an explicit zero and a blank is missing."""
    text = re.sub(r"\[[^]]*\]", "", text)
    if re.sub(r"[$,\s]", "", text) in ("-", "\u2014", "\u2013"):
        return Decimal(0)
    number = displayed_amount(text)
    if number is None or not number.is_finite():
        return None
    return number * scale


def parent_column(label):
    label = normalized_label(label)
    if any(
        term in label
        for term in (
            "noncontrolling",
            "non controlling",
            "preferred",
            "common",
            "cumulative effect",
            "adjustment",
            "revision of prior period",
            "previously reported",
            "effect of adoption",
        )
    ):
        return False
    if label in ("parent", "parent member"):
        return True
    return any(
        term in label
        for term in (
            "stockholders equity",
            "shareholders equity",
            "shareowners equity",
            "total disney equity",
        )
    )


PARENT_ACCOUNTS = {
    "common stock": {"common"},
    "common shares": {"common"},
    "paid in surplus": {"paid_in"},
    "common stock issued amount": {"common"},
    "common stock and additional paid in capital": {"common", "paid_in"},
    "common stock and paid in capital": {"common", "paid_in"},
    "common stock including additional paid in capital": {"common", "paid_in"},
    "additional paid in capital": {"paid_in"},
    "other capital": {"paid_in"},
    "capital in excess of par value": {"paid_in"},
    "retained earnings": {"retained"},
    "retained earnings accumulated deficit": {"retained"},
    "retained earnings and additional paid in capital": {"retained", "paid_in"},
    "accumulated income": {"retained"},
    "accumulated deficit": {"retained"},
    "accumulated deficit retained earnings": {"retained"},
    "accumulated other comprehensive income loss": {"aoci"},
    "accumulated other comprehensive income loss net": {"aoci"},
    "accumulated other comprehensive income aoci": {"aoci"},
    "accumulated other comprehensive loss": {"aoci"},
    "cumulative other comprehensive loss": {"aoci"},
    "accumulated other comprehensive income": {"aoci"},
    "treasury stock": {"treasury"},
    "treasury stock common": {"treasury"},
    "treasury shares at cost": {"treasury"},
    "treasury stock at cost": {"treasury"},
    "treasury stock amount": {"treasury"},
    "preferred stock": {"preferred"},
    "right to recover for covered losses": {"covered_losses"},
}


def closed_parent_accounts(columns, values, total_column, scale):
    """Prove a total equals disjoint parent accounts; an absent NCI is never filled with zero.

    Every displayed amount is rounded to the statement's unit, so the accounts may add
    up to the total only within half a unit per rounded amount (the accounts and the
    total). Every column must still be a recognized parent account.
    """
    roles = set()
    controls = []
    for column, title in enumerate(columns):
        if column == 0 or column == total_column or column >= len(values):
            continue
        amount = numeric(values[column], scale)
        if amount is None:
            continue
        title_key = normalized_label(title).replace(" member", "")
        if (
            "cumulative effect" in title_key
            or "adoption of new accounting" in title_key
            or "revision of prior period" in title_key
            or "redeemable noncontrolling interest" in title_key
        ):
            # Separately displayed adoption changes are not another ownership balance.
            continue
        account_roles = PARENT_ACCOUNTS.get(title_key)
        if not account_roles or roles & account_roles:
            return None
        roles.update(account_roles)
        controls.append({"column": title, "value": format(amount, "f")})
    total = numeric(values[total_column], scale)
    if len(roles) < 2 or total is None:
        return None
    accounts = sum((Decimal(item["value"]) for item in controls), Decimal(0))
    rounding_tolerance = Decimal(scale) / 2 * (len(controls) + 1)
    if abs(accounts - total) > rounding_tolerance:
        return None
    return controls


def nci_column_indices(columns):
    """Prefer overall permanent NCI to subsidiary or adoption-adjustment breakdowns."""
    labels = [
        normalized_label(title).replace(" member", "").removesuffix(" balance")
        for title in columns
    ]
    generic = {
        index
        for index, label in enumerate(labels)
        if label
        in (
            "noncontrolling interests",
            "noncontrolling interest",
            "non controlling interests",
        )
    }
    if generic:
        return generic
    return {
        index
        for index, label in enumerate(labels)
        if ("noncontrolling" in label or "non controlling" in label)
        and "cumulative effect" not in label
        and (
            "redeemable" not in label
            or "nonredeemable" in label
            or "non redeemable" in label
        )
    }


def statement_nci_controls(html, reference):
    """Confirm permanent NCI columns without inferring a balance date from rendered layout."""
    parser = StatementRows()
    parser.feed(html)
    headers = [row for row in parser.rows if row["header"]]
    text = " ".join(cell for row in headers for cell in row["cells"]).lower()
    if "usd" not in text:
        return []
    scale = stated_dollar_scale(text) or 1
    controls = []
    for header in headers:
        columns = expand_columns(header["cells"], header["spans"])
        for column in nci_column_indices(columns):
            for row in parser.rows:
                if row["header"] or row["tags"] != {("us-gaap", GROUP_TAG)}:
                    continue
                values = expand_columns(row["cells"], row["spans"])
                if column >= len(values):
                    continue
                value = numeric(values[column], scale)
                if value is not None:
                    controls.append(
                        {
                            "column": columns[column],
                            "value": format(value, "f"),
                            "statement": reference,
                        }
                    )
    return controls


STATEMENT_TAGS = PARENT_TAGS + (GROUP_TAG,) + COMPONENT_TAGS
# Rows of an accounting-standard adoption restate an opening balance; they are skipped.
ADOPTION_TERMS = ("adoption", "cumulative effect", "accounting standards update")
EQUITY_LABEL_WORDS = (
    "stockholder",
    "shareholder",
    "shareowner",
    "partners capital",
    "partners equity",
)
TOTAL_COLUMN_TITLES = ("total", "total equity", "total capital")
# A parent column with one of these titles may also hold preferred or other equity.
AMBIGUOUS_PARENT_TITLES = (
    "stockholders equity",
    "shareholders equity",
    "total stockholders equity",
    "total shareholders equity",
)


def position(scope, value, tag, label, column, **details):
    """One position read from a statement, with its keys in the order of the reports."""
    return {
        "scope": scope,
        "value": value,
        "tag": tag,
        "label": label,
        "column": column,
        **details,
    }


def header_columns(headers, kind):
    """The header's date columns {column: date} and, in an equity statement, the titles of
    its owner columns (parent, noncontrolling, total)."""
    date_columns = {}
    owner_columns = []
    for row in headers:
        offset = (
            headers[0]["spans"][0]
            if row["cells"] and header_date(row["cells"][0])
            else 0
        )
        for cell, span in zip(row["cells"], row["spans"], strict=True):
            parsed = header_date(cell)
            if parsed:
                for column in range(offset, offset + span):
                    date_columns[column] = parsed
            offset += span
        if kind == "equity" and not any(header_date(cell) for cell in row["cells"]):
            owner_columns = expand_columns(row["cells"], row["spans"])
    return date_columns, owner_columns


def is_parent_equity_label(label):
    """Whether a row label names the owners' total equity, not liabilities or NCI."""
    title = normalized_label(label)
    equity_label = any(word in title for word in EQUITY_LABEL_WORDS)
    equity_label = (
        equity_label
        or bool(re.fullmatch(r"total .+ equity", title))
        or title == "parent equity"
    )
    return equity_label and "liabilities" not in title and "noncontrolling" not in title


def period_end_amount(values, date_columns, end, scale):
    """The row's one amount in the columns dated at the period end, or None."""
    columns = [
        column
        for column, day in date_columns.items()
        if day == end and column < len(values)
    ]
    amounts = [numeric(values[column], scale) for column in columns]
    amounts = [amount for amount in amounts if amount is not None]
    if len(amounts) != 1:
        return None
    return amounts[0]


def noncontrolling_positions(tag, label, values, owner_columns, nci_columns, scale):
    """A component row's amounts in the noncontrolling-interest columns."""
    positions = []
    for column in nci_columns:
        if column < len(values):
            minority = numeric(values[column], scale)
            if minority is not None:
                positions.append(
                    position(
                        "minority",
                        minority,
                        tag,
                        label,
                        owner_columns[column],
                        layout="rollforward",
                    )
                )
    return positions


def group_column_positions(tag, label, values, owner_columns, nci_columns, scale):
    """A group-equity row's amounts in the parent's and the noncontrolling columns."""
    positions = []
    for column, title in enumerate(owner_columns):
        if column and column < len(values) and parent_column(title):
            parent = numeric(values[column], scale)
            if parent is not None:
                stripped = (
                    normalized_label(title)
                    .replace(" member", "")
                    .replace(" deficit", "")
                )
                positions.append(
                    position(
                        "parent",
                        parent,
                        tag,
                        label,
                        title,
                        ambiguous_scope=stripped in AMBIGUOUS_PARENT_TITLES,
                    )
                )
        if column in nci_columns and column < len(values):
            minority = numeric(values[column], scale)
            if minority is not None:
                positions.append(position("minority", minority, tag, label, title))
    return positions


def first_total_column(owner_columns, values):
    """The first owner column with a total or the parent's equity, or None."""
    for column, title in enumerate(owner_columns):
        if not column or column >= len(values):
            continue
        if normalized_label(title) in TOTAL_COLUMN_TITLES or parent_column(title):
            return column
    return None


def scope_of(tag):
    if tag in PARENT_TAGS:
        return "parent"
    if tag == GROUP_TAG:
        return "group"
    return "minority"


def statement_positions(html, end, kind):
    """Read date columns or dated equity roll-forwards; retain explicit parent/group scope.

    A balance sheet, or an equity statement with date columns and no owner columns, is
    read across its date columns ("balance" layout). Otherwise the equity statement is a
    roll-forward: blocks of rows per year, read across its owner columns ("rollforward").
    """
    parser = StatementRows()
    parser.feed(html)
    headers = [row for row in parser.rows if row["header"]]
    text = " ".join(cell for row in headers for cell in row["cells"]).lower()
    if "usd" not in text:
        raise ValueError("Statement currency is not explicitly USD")
    scale = stated_dollar_scale(text) or 1
    date_columns, owner_columns = header_columns(headers, kind)
    nci_columns = nci_column_indices(owner_columns)
    has_owner_totals = any(
        normalized_label(title) in ("total", "total equity") or parent_column(title)
        for title in owner_columns[1:]
    )
    horizontal = kind == "balance" or (date_columns and not has_owner_totals)
    layout = "balance" if horizontal else "rollforward"

    positions = []
    current_date = None
    for row in parser.rows:
        if (
            kind == "balance"
            and positions
            and any(tag == "LiabilitiesAndStockholdersEquity" for _, tag in row["tags"])
        ):
            break
        row_start = len(positions)
        if row["header"] or not row["cells"]:
            continue
        if any(tag.endswith("Axis") for _, tag in row["tags"]):
            # Later blocks describe individual equity accounts or subsidiaries.
            break
        label = row["cells"][0]
        row_date = header_date(label)
        if row_date:
            current_date = row_date
        elif any(term in label.lower() for term in ADOPTION_TERMS):
            continue
        if "[member]" in label.lower():
            continue
        tags = row["tags"]
        if len(tags) != 1:
            continue
        taxonomy, tag = next(iter(tags))
        if taxonomy != "us-gaap" or tag not in STATEMENT_TAGS:
            continue
        values = expand_columns(row["cells"], row["spans"])

        if horizontal:
            if "beginning" in label.lower():
                continue
            if tag in PARENT_TAGS and not is_parent_equity_label(label):
                continue
            amount = period_end_amount(values, date_columns, end, scale)
            if amount is None:
                continue
            source_column = str(end)
        else:
            if current_date != end:
                continue
            if tag in COMPONENT_TAGS:
                positions.extend(
                    noncontrolling_positions(
                        tag, label, values, owner_columns, nci_columns, scale
                    )
                )
                continue
            if tag == GROUP_TAG:
                positions.extend(
                    group_column_positions(
                        tag, label, values, owner_columns, nci_columns, scale
                    )
                )
            total_column = first_total_column(owner_columns, values)
            amount = None
            if total_column is not None:
                amount = numeric(values[total_column], scale)
            if amount is None:
                # A group row without a total keeps its column positions, without a layout.
                continue
            source_column = owner_columns[total_column]
            if tag == GROUP_TAG:
                controls = closed_parent_accounts(
                    owner_columns, values, total_column, scale
                )
                if controls:
                    positions.append(
                        position(
                            "parent",
                            amount,
                            tag,
                            label,
                            source_column,
                            scope_control=controls,
                        )
                    )

        positions.append(position(scope_of(tag), amount, tag, label, source_column))
        for added in positions[row_start:]:
            added["layout"] = layout
    return positions


def rejected(fact):
    key = (fact["source_cik"], str(fact["period_end"]), fact["accession"], fact["tag"])
    expected = REJECTED_FACTS.get(key)
    return expected is not None and fact["value"] == Decimal(expected)


def select_components(positions, facts, cik, accession, end, calendar, primary_cik):
    """Select an explicit parent position, or deduct a separately reported total NCI."""
    available = [
        fact
        for fact in facts
        if fact["metric"] == "equity"
        and canonical_period(fact, calendar)[1] == end
        and (
            fact.get("history_eligible", True)
            or HISTORY_FALLBACKS.get((primary_cik, str(end))) == fact["source_cik"]
        )
        and not rejected(fact)
    ]
    anchors = [
        fact
        for fact in available
        if fact["source_cik"] == cik and fact["accession"] == accession
    ]
    if not anchors:
        raise ValueError("No stored source anchor for this statement and date")
    anchor = max(anchors, key=lambda fact: fact["tag"] == GROUP_TAG)

    def reported_position(position):
        return dict(
            anchor,
            tag=position["tag"],
            value=position["value"],
            statement_label=position["label"],
            statement_column=position["column"],
            _statement_position=True,
            _scope_control=position.get("scope_control"),
        )

    parents = []
    for position in positions:
        if position["scope"] != "parent":
            continue
        if position.get("ambiguous_scope"):
            exact_parent = any(
                fact["tag"] in PARENT_TAGS and fact["value"] == position["value"]
                for fact in anchors
            )
            reconciled = any(
                group["scope"] == "group"
                and minority["scope"] == "minority"
                and group["value"] - minority["value"] == position["value"]
                and (
                    minority.get("layout") == "balance"
                    or minority["label"] == group["label"]
                    or minority["tag"] in COMPONENT_TAGS
                )
                for group in positions
                for minority in positions
            )
            if not exact_parent and not reconciled:
                continue
        parents.append(position)
    if len({position["value"] for position in parents}) > 1:
        raise ValueError("Conflicting parent-equity scopes in the same statement")
    if parents:
        amount = parents[0]["value"]
        matching = [
            fact
            for fact in available
            if fact["source_cik"] == cik
            and fact["tag"] in PARENT_TAGS
            and fact["value"] == amount
        ]
        exact = [fact for fact in matching if fact["accession"] == accession]
        if exact or matching:
            source = max(
                exact or matching, key=lambda fact: (fact["filed"], fact["accession"])
            )
        else:
            source = reported_position(parents[0])
        return [source], [1], amount, None

    groups = [position for position in positions if position["scope"] == "group"]
    if len({position["value"] for position in groups}) != 1:
        raise ValueError("No unique group-equity position for this date")
    group_sources = [
        fact
        for fact in anchors
        if fact["tag"] == GROUP_TAG and fact["value"] == groups[0]["value"]
    ]
    if len(group_sources) != 1:
        raise ValueError("Reported group equity does not match its source fact")
    minorities = [
        position
        for position in positions
        if position["scope"] == "minority"
        and (
            position.get("layout") == "balance"
            or position["label"] == groups[0]["label"]
            or position["tag"] in COMPONENT_TAGS
        )
    ]
    unique = {
        (
            position["tag"],
            position["label"],
            position["column"],
            position["value"],
        ): position
        for position in minorities
    }
    minorities = list(unique.values())
    if len(minorities) != 1:
        raise ValueError("No unique explicitly reported total noncontrolling interest")
    minority = reported_position(minorities[0])
    amount = group_sources[0]["value"] - minority["value"]
    return (
        [group_sources[0], minority],
        [1, -1],
        amount,
        "Group equity - noncontrolling interests",
    )


def source_choices(task, cik, accession, filed, entry, calendar, statement_end=None):
    """Review one filing of a period against its cached statements and instance.

    Returns (choices, issues, found, visible parent amounts). Choices from the
    original XBRL instance take precedence over rendered statements: it retains
    exact dates omitted by some SEC HTML renders, and an explicit parent fact
    takes precedence over rounded group-minus-NCI. statement_end is the balance date
    the filing itself uses when it differs from the canonical one (a reviewed
    fiscal-period alias); source facts still match by the canonical date.
    """
    end = task["period"].period_end
    position_end = statement_end or end
    issues = []
    visible_parents = set()
    found = False
    statement_choices, instance_choices = [], []
    for kind in ("balance", "equity", "instance"):
        filenames = (
            ["instance"]
            if kind == "instance" and "instance" in entry
            else entry.get(kind + "_files", [])
        )
        for filename in filenames:
            if filename not in entry:
                continue
            try:
                path = verify_reference(entry[filename])
                if kind == "instance":
                    nci_controls = []
                    nci_statement_files = entry.get("equity_files", []) + entry.get(
                        "scope_files", []
                    )
                    for statement_file in nci_statement_files:
                        if statement_file not in entry:
                            continue
                        reference = entry[statement_file]
                        body = verify_reference(reference).read_text(encoding="utf-8")
                        nci_controls.extend(statement_nci_controls(body, reference))
                    nci_controls.extend(reviewed_nci_controls(task, cik, accession))
                    positions = instant_equity_positions(
                        path.read_bytes(), cik, position_end, nci_controls=nci_controls
                    )
                else:
                    positions = statement_positions(
                        path.read_text(encoding="utf-8"), position_end, kind
                    )
                visible_parents.update(
                    position["value"]
                    for position in positions
                    if position["scope"] == "parent"
                )
                selected, coefficients, value, calculation = select_components(
                    positions,
                    task["facts"],
                    cik,
                    accession,
                    end,
                    calendar,
                    task["primary"],
                )
                for fact in selected:
                    if fact.get("_statement_position"):
                        fact["statement_url"] = entry[filename]["url"]
                anchor = next(
                    fact
                    for fact in task["facts"]
                    if fact["metric"] == "equity"
                    and fact["source_cik"] == cik
                    and fact["accession"] == accession
                    and canonical_period(fact, calendar)[1] == end
                    and not rejected(fact)
                )
                destination = (
                    instance_choices if kind == "instance" else statement_choices
                )
                destination.append(
                    {
                        "anchor": fact_identity(anchor),
                        "scope_controls": [
                            fact["_scope_control"]
                            for fact in selected
                            if fact.get("_scope_control")
                        ],
                        "observed_sha256": variants_fingerprint(task["variants"]),
                        "value": format(value, "f"),
                        "filed": str(filed),
                        "accession": accession,
                        "components": [
                            {
                                "fact": fact_identity(fact),
                                "coefficient": coefficient,
                                **(
                                    {"statement_position": True}
                                    if fact.get("_statement_position")
                                    else {}
                                ),
                                **(
                                    {"history_fallback": True}
                                    if not fact["history_eligible"]
                                    else {}
                                ),
                            }
                            for fact, coefficient in zip(
                                selected, coefficients, strict=True
                            )
                        ],
                        "calculation": calculation,
                        "note": "Verified against the pinned equity position. Additional statement columns retain their original row concept and column label; source facts and alternative definitions are retained.",
                        "summary": entry["summary"],
                        "statement": entry[filename],
                    }
                )
                found = True
            except (OSError, ValueError, ET.ParseError) as exc:
                issues.append(str(exc))
    choices = instance_choices or statement_choices
    return choices, issues, found, visible_parents


def earlier_annual_fact(task, current, tags, calendar):
    """Return the newest annual-report fact with the same amount for the same day."""
    end = task["period"].period_end
    older = [
        fact
        for fact in task["facts"]
        if fact["metric"] == "equity"
        and fact["history_eligible"]
        and fact["source_cik"] == current["source_cik"]
        and fact["tag"] in tags
        and fact["value"] == current["value"]
        and fact["form"] in ANNUAL_REPORT_FORMS
        and fact["filed"] <= current["filed"]
        and 0 <= (fact["filed"] - end).days <= 450
        and canonical_period(fact, calendar)[1] == end
    ]
    if not older:
        return None
    return max(older, key=lambda fact: (fact["filed"], fact["accession"]))


def group_confirmed_by_annual_report(
    task, evidence, calendar, visible_parents, alternative_jobs
):
    """Accept the latest group-equity total that an earlier annual report closes to parent accounts.

    A quarterly report can repeat the year-end total without the account columns
    that show it holds no noncontrolling interest (SYK 2025-12-31 in its 2026
    10-Q). When the year-end annual roll-forward reports the same total and its
    parent accounts add up to it, the parent scope is established there; the
    latest fact remains the selected version.
    """
    end = task["period"].period_end
    current_dates = {filed for _, _, filed in task["sources"]}
    current_group = [
        fact
        for fact in task["facts"]
        if fact["metric"] == "equity"
        and fact["history_eligible"]
        and fact["tag"] == GROUP_TAG
        and fact["filed"] in current_dates
        and canonical_period(fact, calendar)[1] == end
        and not rejected(fact)
    ]
    amounts = {fact["value"] for fact in current_group}
    if len(amounts) != 1 or visible_parents - amounts:
        return None
    current = max(current_group, key=lambda fact: (fact["filed"], fact["accession"]))
    old = earlier_annual_fact(task, current, (GROUP_TAG,), calendar)
    if old is None or old["accession"] == current["accession"]:
        return None

    source = old["source_cik"] + ":" + old["accession"]
    entry = evidence.get(source, {})
    for kind in ("balance", "equity"):
        if kind + "_files" not in entry:
            alternative_jobs.add((source, kind))
    annual_choices, _, _, _ = source_choices(
        task, old["source_cik"], old["accession"], old["filed"], entry, calendar
    )
    annual_amounts = {Decimal(choice["value"]) for choice in annual_choices}
    if annual_amounts != {current["value"]}:
        return None
    closed = [
        choice
        for choice in annual_choices
        if choice["scope_controls"] and len(choice["components"]) == 1
    ]
    if not closed:
        return None
    return {
        "observed_sha256": variants_fingerprint(task["variants"]),
        "value": format(current["value"], "f"),
        "filed": str(current["filed"]),
        "accession": current["accession"],
        "anchor": fact_identity(current),
        "scope_controls": closed[0]["scope_controls"],
        "components": [{"fact": fact_identity(current), "coefficient": 1}],
        "calculation": None,
        "note": "The latest group-equity fact is unchanged from the year-end annual statement for the same day, where the parent equity accounts add up to the total without noncontrolling interest. Both filing versions are pinned; a new snapshot requires review.",
        "summary": closed[0]["summary"],
        "statement": closed[0]["statement"],
    }


def equity_tasks():
    """Build review periods from the frozen source cache without using prior approvals."""
    issuers = identifiers()
    history = read_json(HISTORY_INDEX) if HISTORY_INDEX.exists() else {"issuers": {}}
    calendar = fiscal_rules()
    tasks = []
    _, companies = load_all_sec()
    for ticker, (entry, body) in companies:
        facts = prepare_company_facts(
            entry, body, issuers[ticker].get("history"), history
        )
        for period in annual_periods(facts, equity_policy={}):
            primary = period_issuer(
                facts, period.period_start, period.period_end, calendar
            )
            variants = period.metrics["equity"].variants
            # A prior approval may append calculation components; only normal candidates define the snapshot.
            variants = [
                variant for variant in variants if variant.tag not in COMPONENT_TAGS
            ]
            eligible = [
                fact
                for fact in facts
                if fact["metric"] == "equity"
                and fact["history_eligible"]
                and canonical_period(fact, calendar)[1] == period.period_end
                and not rejected(fact)
            ]
            if not eligible:
                fallback = HISTORY_FALLBACKS.get(
                    (primary or "", str(period.period_end))
                )
                eligible = [
                    fact
                    for fact in facts
                    if fact["metric"] == "equity"
                    and fact["source_cik"] == fallback
                    and canonical_period(fact, calendar)[1] == period.period_end
                ]
            latest = max((fact["filed"] for fact in eligible), default=None)
            sources = {
                (fact["source_cik"], fact["accession"], fact["filed"])
                for fact in eligible
                if fact["filed"] == latest
            }
            tasks.append(
                {
                    "ticker": ticker,
                    "primary": primary,
                    "period": period,
                    "variants": variants,
                    "facts": facts,
                    "sources": sources,
                }
            )
    return tasks, calendar


def source_review(task, evidence, calendar, alternative_jobs):
    """The choices that the period's own filings support, with the issues found.

    A filing without a verified position adds its missing statements to
    `alternative_jobs`, the files to download in a --fetch run.
    """
    choices, issues = [], []
    visible_parents = set()
    for cik, accession, filed in sorted(task["sources"]):
        source = cik + ":" + accession
        entry = evidence.get(source, {})
        found_choices, found_issues, found, parents = source_choices(
            task, cik, accession, filed, entry, calendar
        )
        choices.extend(found_choices)
        issues.extend(found_issues)
        visible_parents.update(parents)
        if not found:
            for kind in ("balance", "equity"):
                if kind + "_files" not in entry:
                    alternative_jobs.add((source, kind))
            issues.append(
                entry.get(
                    "download_issue",
                    "No verified parent-equity position in cached face statements",
                )
            )
    return choices, issues, visible_parents


def earlier_balance_choices(task, current, evidence, calendar, alternative_jobs):
    """The latest parent fact, when an earlier balance sheet for the same day shows it.

    Returns (choices, issues). The earlier annual report must show exactly this amount as
    the parent's position; both filing versions are then pinned.
    """
    end = task["period"].period_end
    choices, issues = [], []
    old = earlier_annual_fact(task, current, PARENT_TAGS, calendar)
    if not old:
        return choices, issues
    source = old["source_cik"] + ":" + old["accession"]
    entry = evidence.get(source, {})
    if "balance_files" not in entry:
        alternative_jobs.add((source, "balance"))
    for filename in entry.get("balance_files", []):
        if filename not in entry:
            continue
        try:
            positions = statement_positions(
                verify_reference(entry[filename]).read_text(encoding="utf-8"),
                end,
                "balance",
            )
        except (OSError, ValueError) as exc:
            issues.append(str(exc))
            continue
        parent_amounts = {
            position["value"] for position in positions if position["scope"] == "parent"
        }
        if parent_amounts == {current["value"]}:
            choices.append(
                {
                    "observed_sha256": variants_fingerprint(task["variants"]),
                    "value": format(current["value"], "f"),
                    "filed": str(current["filed"]),
                    "accession": current["accession"],
                    "anchor": fact_identity(current),
                    "components": [
                        {
                            "fact": fact_identity(current),
                            "coefficient": 1,
                        }
                    ],
                    "calculation": None,
                    "note": "The latest parent-equity fact is unchanged from the explicit parent position on an earlier balance sheet for the same day. Both filing versions are pinned; a new snapshot requires review.",
                    "summary": entry["summary"],
                    "statement": entry[filename],
                }
            )
    return choices, issues


def fallback_choices(task, evidence, calendar, visible_parents, alternative_jobs):
    """Choices for a period whose own filings select nothing. Returns (choices, issues).

    One parent amount in the latest filings, which no statement contradicts, may be
    confirmed by an earlier balance sheet; without any parent fact, the group balance
    may be confirmed by the annual report.
    """
    end = task["period"].period_end
    choices, issues = [], []
    current_dates = {filed for _, _, filed in task["sources"]}
    current_parent: list[dict[str, Any]] = [
        fact
        for fact in task["facts"]
        if fact["metric"] == "equity"
        and fact["history_eligible"]
        and fact["tag"] in PARENT_TAGS
        and fact["filed"] in current_dates
        and canonical_period(fact, calendar)[1] == end
    ]
    amounts = {fact["value"] for fact in current_parent}
    if len(amounts) == 1 and not (visible_parents - amounts):
        current = max(
            current_parent, key=lambda fact: (fact["filed"], fact["accession"])
        )
        found_choices, found_issues = earlier_balance_choices(
            task, current, evidence, calendar, alternative_jobs
        )
        choices.extend(found_choices)
        issues.extend(found_issues)
    if not current_parent:
        confirmed = group_confirmed_by_annual_report(
            task, evidence, calendar, visible_parents, alternative_jobs
        )
        if confirmed:
            choices.append(confirmed)
    return choices, issues


def unresolved_period(task, evidence, issues, alternative_jobs):
    """The policy entry of a period without a selected parent balance.

    A filing with an instance but no scope evidence adds it to `alternative_jobs`.
    """
    conflicting = any("Conflicting" in reason for reason in issues)
    note = (
        "Reported versions or ownership scopes disagree; no parent balance has been selected."
        if conflicting
        else "The parent balance has not yet been matched to this date and ownership scope in the source report."
    )
    for cik, accession, _ in task["sources"]:
        source = cik + ":" + accession
        entry = evidence.get(source, {})
        if "instance" in entry and "scope_files" not in entry:
            alternative_jobs.add((source, "scope"))
    return {
        "note": note,
        "sources": [
            {
                "source_cik": cik,
                "accession": accession,
                "filed": str(filed),
                "statements": [
                    reference
                    for name, reference in evidence.get(
                        cik + ":" + accession, {}
                    ).items()
                    if name.endswith(".htm") and isinstance(reference, dict)
                ],
            }
            for cik, accession, filed in sorted(task["sources"])
        ],
        "ticker": task["ticker"],
        "fiscal_year": task["period"].fiscal_year,
        "reasons": sorted(set(issues)) or ["Conflicting parent-equity amounts"],
    }


def equity_report(tasks, policy):
    """The review report: approved and unresolved periods per company, and totals."""
    report = {"status": "reviewed", "companies": {}, "totals": {}}
    for task in tasks:
        key = f"{task['primary']}:{task['period'].period_end}"
        company = report["companies"].setdefault(
            task["ticker"], {"approved": 0, "unresolved": []}
        )
        if key in policy["periods"]:
            company["approved"] += 1
        else:
            company["unresolved"].append(policy["unresolved"][key])
    report["totals"] = {
        "companies": len(report["companies"]),
        "periods": len(tasks),
        "approved": len(policy["periods"]),
        "unresolved": len(policy["unresolved"]),
    }
    if policy["unresolved"]:
        report["status"] = "completed_with_gaps"
    return report


def review_equity(fetch=False):
    """Prepare exact period approvals; unresolved positions stay visible without invented zeros."""
    tasks, calendar = equity_tasks()
    evidence = (
        read_json(EVIDENCE_INDEX).get("filings", {}) if EVIDENCE_INDEX.exists() else {}
    )
    jobs = set()
    for task in tasks:
        for cik, accession, filed in task["sources"]:
            kind = (
                "equity"
                if (filed - task["period"].period_end).days > 450
                else "balance"
            )
            jobs.add((cik + ":" + accession, kind))
    if fetch:
        cache_evidence(jobs, evidence)
    policy = {
        "version": 1,
        "selection_sha256": sha256(SELECTION),
        "definition": "Parent owners' equity, including preferred equity, excluding NCI.",
        "method": "Match exact reported positions, dates, units and source facts; retain all original alternatives.",
        "periods": {},
        "unresolved": {},
    }
    alternative_jobs = set()
    for task in tasks:
        key = f"{task['primary']}:{task['period'].period_end}"
        choices, issues, visible_parents = source_review(
            task, evidence, calendar, alternative_jobs
        )
        if not choices or len({Decimal(choice["value"]) for choice in choices}) > 1:
            for cik, accession, _ in task["sources"]:
                source = cik + ":" + accession
                if "instance" not in evidence.get(source, {}):
                    alternative_jobs.add((source, "instance"))
        if not choices:
            found_choices, found_issues = fallback_choices(
                task, evidence, calendar, visible_parents, alternative_jobs
            )
            choices.extend(found_choices)
            issues.extend(found_issues)
        if choices and len({Decimal(choice["value"]) for choice in choices}) == 1:
            policy["periods"][key] = min(
                choices, key=lambda choice: len(choice["components"])
            )
        else:
            policy["unresolved"][key] = unresolved_period(
                task, evidence, issues, alternative_jobs
            )
    if fetch and alternative_jobs:
        cache_evidence(alternative_jobs, evidence)
        return review_equity(fetch=False)
    report = equity_report(tasks, policy)
    policy["excluded_variants"] = [
        {
            "source_cik": cik,
            "period_end": end,
            "accession": accession,
            "tag": tag,
            "value": value,
            "reason": "Reviewed historical tag misuse: this is not a whole-equity balance. Original facts remain stored.",
        }
        for (cik, end, accession, tag), value in REJECTED_FACTS.items()
    ]
    write_json(RULES_PATH, policy)
    write_json(ROOT / "data/processed/sec-equity-report.json", report)
    return {
        "status": report["status"],
        **report["totals"],
        "issues": policy["unresolved"],
    }
