"""Select verified operating cash flow and retain its economic scope."""

from decimal import Decimal

from app.exact_sums import exact_sum
from app.fact_identity import (
    add_selected_sources,
    fact_identity,
    period_issuer,
    variants_fingerprint,
)
from app.fiscal_periods import canonical_period, period_key
from app.policy_files import DATA_DIRECTORY, load_policy
from app.schemas.stock import AnnualMetric, FilingValue

RULES_PATH = DATA_DIRECTORY / "operating-cash-flow-rules.json"
TOTAL_TAG = "NetCashProvidedByUsedInOperatingActivities"
CONTINUING_TAG = "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"
DISCONTINUED_CASH_TAG = "NetCashProvidedByUsedInDiscontinuedOperations"
DISCONTINUED_TAG = "CashProvidedByUsedInOperatingActivitiesDiscontinuedOperations"
DEFINITION = "Net cash from operating activities of the whole company, including discontinued operations."
CONTINUING_DEFINITION = "Net cash from operating activities of continuing operations, excluding discontinued operations."


def cash_flow_rules():
    document = load_policy(RULES_PATH, "operating-cash-flow")
    return {
        **document.get("unresolved", {}),
        **document.get("unavailable", {}),
        **document["periods"],
    }


# A reviewed component may hold only these concepts.
COMPONENT_TAGS = (TOTAL_TAG, CONTINUING_TAG, DISCONTINUED_TAG, DISCONTINUED_CASH_TAG)
DISCONTINUED_TAGS = {DISCONTINUED_TAG, DISCONTINUED_CASH_TAG}


def statement_position_source(component, rule, facts):
    """A component read from the statement table, as the fact it was read next to.

    The anchor is the stored fact of the same row's filing; the position must come from
    the anchor's filing, form and period and from the reviewed statement. None otherwise.
    """
    anchors = [fact for fact in facts if fact_identity(fact) == rule["anchor"]]
    if len(anchors) != 1:
        return None
    anchor = anchors[0]
    position = FilingValue.model_validate(component["fact"])
    if (
        position.source_cik != anchor["source_cik"]
        or position.accession != anchor["accession"]
        or position.filed != anchor["filed"]
        or position.form != anchor["form"]
        or position.period_start != anchor["period_start"]
        or position.period_end != anchor["period_end"]
        or position.statement_url != rule["statement"]["url"]
        or not position.statement_label
        or not position.statement_column
    ):
        return None
    return dict(anchor, **position.model_dump())


def is_reviewed_source(source, component, issuer, start, end, calendar):
    """Whether a source is this issuer's annual operating cash flow in USD for the period.

    The generic discontinued-operations cash concept counts only when it was read from
    the statement on a row whose label says it is operating cash flow.
    """
    if (
        source["metric"] != "operating_cash_flow"
        or not source.get("history_eligible", True)
        or source["source_cik"] != issuer
        or source["unit"] != "USD"
        or source["taxonomy"] != "us-gaap"
        or source["period_kind"] != "annual"
        or canonical_period(source, calendar) != (start, end)
        or source["tag"] not in COMPONENT_TAGS
    ):
        return False
    if source["tag"] == DISCONTINUED_CASH_TAG:
        label = (source.get("statement_label") or "").lower()
        if (
            not component.get("statement_position")
            or "operating" not in label
            or "discontinued" not in label
        ):
            return False
    return True


def component_source(component, rule, facts, issuer, start, end, calendar):
    """The reviewed source of one component, or None when the facts no longer match it."""
    if component["coefficient"] != 1:
        return None
    if component.get("statement_position"):
        source = statement_position_source(component, rule, facts)
    else:
        matches = [fact for fact in facts if fact_identity(fact) == component["fact"]]
        source = matches[0] if len(matches) == 1 else None
    if source is None:
        return None
    if not is_reviewed_source(source, component, issuer, start, end, calendar):
        return None
    return FilingValue.model_validate(source)


def is_coherent_selection(selected, variants, rule):
    """Whether the selected sources can be added up into one value.

    They come from one filing and period, are not a discontinued part alone, and no tag
    of theirs has two values in its filing. Two sources are a continuing part and a
    discontinued part.
    """
    if not selected:
        return False
    filings = {
        (
            source.source_cik,
            source.accession,
            source.filed,
            source.period_start,
            source.period_end,
        )
        for source in selected
    }
    if len(filings) != 1:
        return False
    if len(selected) == 1 and selected[0].tag in DISCONTINUED_TAGS:
        return False
    for source in selected:
        same_tag = [
            v
            for v in variants
            if v.source_cik == source.source_cik
            and v.taxonomy == source.taxonomy
            and v.tag == source.tag
            and v.unit == source.unit
            and v.filed == source.filed
        ]
        if len({v.value for v in same_tag}) > 1:
            return False
    if len(selected) > 1:
        tags = {source.tag for source in selected}
        allowed = CONTINUING_TAG in tags and len(tags & DISCONTINUED_TAGS) == 1
        if TOTAL_TAG in tags and len(tags & DISCONTINUED_TAGS) == 1:
            # Some filers use the total concept for an explicitly continuing-only row.
            allowed = rule["components"][0].get("scope") == "continuing"
        if not allowed:
            return False
    return len(selected) <= 2


def older_statement_is_confirmed(
    selected, variants, rule, facts, issuer, start, end, calendar
):
    """Whether a reviewed older statement may stand although a later filing exists.

    Four reviewed comparisons preserve an explicit zero of discontinued operations in an
    older complete statement: the latest filing must state the same continuing amount,
    and amounts from different filing versions are never combined.
    """
    comparison = rule.get("current_continuing")
    if not comparison or len(selected) != 2 or selected[1].value != 0:
        return False
    matches = [fact for fact in facts if fact_identity(fact) == comparison]
    if len(matches) != 1:
        return False
    current = matches[0]
    latest_values = {
        variant.value
        for variant in variants
        if variant.source_cik == current["source_cik"]
        and variant.taxonomy == current["taxonomy"]
        and variant.tag == current["tag"]
        and variant.unit == current["unit"]
        and variant.filed == current["filed"]
    }
    if latest_values != {current["value"]}:
        return False
    latest_filed = max(variant.filed for variant in variants)
    if (
        current["metric"] != "operating_cash_flow"
        or not current.get("history_eligible", True)
        or current["source_cik"] != issuer
        or current["unit"] != "USD"
        or current["taxonomy"] != "us-gaap"
        or current["tag"] not in (TOTAL_TAG, CONTINUING_TAG)
        or current["period_kind"] != "annual"
        or canonical_period(current, calendar) != (start, end)
        or current["filed"] != latest_filed
        or current["filed"] <= selected[0].filed
        or current["value"] != selected[0].value
        or selected[1].tag != DISCONTINUED_TAG
    ):
        return False
    return True


def select_cash_flow(variants, start, end, *, facts, calendar, rules=None):
    """Require a reviewed snapshot and coherent reported sources; retain all definitions."""
    rules = cash_flow_rules() if rules is None else rules
    issuer = period_issuer(facts, start, end, calendar)
    rule = rules.get(period_key(issuer, start, end))
    result = AnnualMetric(
        status="needs_review" if variants else "not_available",
        variants=list(variants),
        selection_note=DEFINITION
        + " The reported total has not been verified for this snapshot.",
    )
    if not rule:
        return result
    if rule["observed_sha256"] != variants_fingerprint(variants):
        result.selection_note = (
            DEFINITION + " The source snapshot changed and requires a new review."
        )
        return result
    if "components" not in rule:
        if rule.get("status") == "not_available":
            result.status = "not_available"
        result.selection_note = DEFINITION + " " + rule["note"]
        return result
    scope = rule.get("scope", "total")
    if scope not in ("total", "continuing"):
        return result
    if scope == "continuing" and (
        len(rule["components"]) != 1
        or rule["components"][0].get("scope") != "continuing"
    ):
        return result

    selected = []
    for component in rule["components"]:
        source = component_source(component, rule, facts, issuer, start, end, calendar)
        if source is None:
            return result
        selected.append(source)
    if not is_coherent_selection(selected, variants, rule):
        return result
    value = exact_sum(source.value for source in selected)
    if value != Decimal(rule["value"]):
        return result
    from_older_filing = variants and selected[0].filed != max(
        variant.filed for variant in variants
    )
    if from_older_filing and not older_statement_is_confirmed(
        selected, variants, rule, facts, issuer, start, end, calendar
    ):
        return result

    add_selected_sources(result.variants, selected)
    result.status = "ready"
    result.value = value
    result.selected_sources = selected
    result.selected_tag = selected[0].tag if len(selected) == 1 else None
    result.calculation = rule.get("calculation")
    result.scope = scope
    definition = CONTINUING_DEFINITION if scope == "continuing" else DEFINITION
    result.selection_note = definition + " " + rule["note"]
    return result
