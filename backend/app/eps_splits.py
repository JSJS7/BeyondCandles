"""Present frozen SEC EPS on a reviewed, common share-count basis."""

import hashlib
import json
import logging
from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction
from functools import lru_cache

from app.fact_identity import exact_number_text, fact_identity
from app.policy_files import DATA_DIRECTORY
from app.schemas.stock import EpsShareBasis, EpsSplit

RULES_PATH = DATA_DIRECTORY / "eps-split-rules.json"
# The approvals hold for one price snapshot and one company catalogue.
MANIFEST_PATH = DATA_DIRECTORY / "manifest.json"
CATALOGUE_PATH = DATA_DIRECTORY / "companies-200.json"
LATEST_VIEW_NOTE = "This is a latest-source view, not point-in-time data."
logger = logging.getLogger(__name__)


def sources_fingerprint(periods):
    """Bind approval to the actual EPS definition, issuer, period and filing version."""
    sources = []
    for period in periods:
        metric = period.metrics["eps_diluted"]
        if metric.status != "ready":
            continue
        facts = []
        for source in metric.selected_sources:
            identity = fact_identity(source)
            for key in ("statement_url", "statement_label", "statement_column"):
                identity.pop(key, None)
            facts.append(identity)
        number = None
        if metric.value is not None:
            number = exact_number_text(metric.value)
        sources.append(
            {
                "start": str(period.period_start),
                "end": str(period.period_end),
                "basis": metric.eps_basis,
                "value": number,
                "facts": facts,
            }
        )
    sources.sort(key=lambda item: (item["start"], item["end"]))
    encoded = json.dumps(sources, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def validate_share_exchanges(ticker, approval):
    """Several issuers share one EPS basis only through reviewed one-for-one exchanges.

    Each predecessor must lead, exchange by exchange, to the single current issuer. Another
    exchange ratio would change the per-share scale and is not supported.
    """
    issuers = set(approval.get("source_ciks", []))
    successor_of = {}
    for exchange in approval.get("share_exchanges", []):
        from_cik = exchange["from_cik"]
        to_cik = exchange["to_cik"]
        if from_cik not in issuers or to_cik not in issuers or from_cik == to_cik:
            raise ValueError(f"Share exchange issuer is not approved: {ticker}")
        if from_cik in successor_of:
            raise ValueError(f"Predecessor has several share exchanges: {ticker}")
        if (exchange["new_shares"], exchange["old_shares"]) != (1, 1):
            raise ValueError(
                f"Only one-for-one share exchanges are supported: {ticker}"
            )
        if not exchange.get("evidence", {}).get("url"):
            raise ValueError(f"Share exchange requires source evidence: {ticker}")
        successor_of[from_cik] = to_cik
    current_issuers = issuers - set(successor_of)
    if issuers and len(current_issuers) != 1:
        raise ValueError(
            f"Every predecessor requires a reviewed share exchange: {ticker}"
        )
    for predecessor in successor_of:
        visited = set()
        issuer = predecessor
        while issuer in successor_of:
            if issuer in visited:
                raise ValueError(f"Share exchanges form a cycle: {ticker}")
            visited.add(issuer)
            issuer = successor_of[issuer]


def has_vendor_event(action):
    """Whether the price vendor recorded the action; most actions are its own events.

    A share exchange at another ratio than one for one under the same issuer (Charter's
    0.9042 in the Time Warner Cable merger) changes the share count without any vendor
    event, so earlier vendor prices stay those of the old shares.
    """
    return action.get("vendor_event", True)


@lru_cache(maxsize=1)
def load_rules(stamps):
    document = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    selection_hash = hashlib.sha256(CATALOGUE_PATH.read_bytes()).hexdigest()
    if document["version"] != 1:
        raise ValueError("Unsupported EPS split policy version")
    if (
        document["price_manifest_sha256"] != manifest["sha256"]
        or document["selection_sha256"] != selection_hash
    ):
        raise ValueError(
            "EPS share basis does not match the active prices or catalogue"
        )
    basis_date = date.fromisoformat(document["basis_date"])
    keys = set()
    for action in document["actions"]:
        key = action["ticker"], action["date"]
        if key in keys or date.fromisoformat(action["date"]) > basis_date:
            raise ValueError("Duplicate or future EPS split")
        keys.add(key)
        price_step = action.get("vendor_prices_unadjusted_before")
        if not has_vendor_event(action):
            # A share exchange the vendor never recorded (CHTR 2016, N120): its prices
            # keep the old share count, so the vendor ratio is one and nothing more.
            vendor_ratio = (action["vendor_new_shares"], action["vendor_old_shares"])
            if vendor_ratio != (1, 1) or price_step is not None:
                raise ValueError("An action without a vendor event has no vendor ratio")
        if price_step is not None:
            split_day = date.fromisoformat(action["date"])
            # The vendor cannot have adjusted its prices later than the split itself.
            if date.fromisoformat(price_step) > split_day:
                raise ValueError("Vendor price step follows the EPS split")
        EpsSplit.model_validate(action)
        approval = document["companies"].get(action["ticker"], {})
        if action["source_cik"] not in approval.get("source_ciks", []):
            raise ValueError("Split issuer does not match its reviewed EPS sources")
    for ticker, approval in document["companies"].items():
        validate_share_exchanges(ticker, approval)
    return document


def split_rules():
    paths = (RULES_PATH, MANIFEST_PATH, CATALOGUE_PATH)
    return load_rules(tuple(path.stat().st_mtime_ns for path in paths))


def splits_after(policy, ticker, filed):
    """The ticker's reviewed share-count changes dated after a filing.

    A per-share value or share count filed earlier is still on the basis before them;
    changes on or before the filing date are already reflected in it.
    """
    return [
        EpsSplit.model_validate(action)
        for action in policy["actions"]
        if action["ticker"] == ticker and filed < date.fromisoformat(action["date"])
    ]


def share_count_ratio(actions):
    """Multiply exact new/old share counts; never use dividend or vendor spin-off factors."""
    ratio = Fraction(1)
    for action in actions:
        ratio *= Fraction(action.new_shares, action.old_shares)
    return ratio


def adjusted_eps(reported, ratio):
    """Round only the final result, retaining ten decimal places and exact input metadata."""
    if ratio == 1:
        return reported
    with localcontext() as context:
        context.prec = 60
        result = reported * Decimal(ratio.denominator) / Decimal(ratio.numerator)
        return result.quantize(Decimal("0.0000000001"))


def mark_eps_for_review(metric):
    metric.status = "needs_review"
    metric.value = None
    metric.selection_note = (
        "EPS share basis requires review after a source or price change."
    )


def normalize_eps(ticker, periods, rules=None):
    """Return copies; raw facts and the reported annual aggregator remain unchanged."""
    result = [period.model_copy(deep=True) for period in periods]
    if not any(p.metrics["eps_diluted"].status == "ready" for p in result):
        return result
    try:
        policy = split_rules() if rules is None else rules
    except (OSError, ValueError, KeyError) as error:
        # Fail closed for the API, but keep the cause visible to the operator.
        logger.warning("EPS split rules are unusable; EPS needs review: %r", error)
        policy = {}
    approval = policy.get("companies", {}).get(ticker)
    approved = approval and approval["observed_sha256"] == sources_fingerprint(periods)
    # Approved issuers are linked by reviewed one-for-one share exchanges, so they share
    # one share basis and every later split of the ticker also restates predecessor filings.
    shared_basis_issuers = approval.get("source_ciks", []) if approval else []
    for period in result:
        metric = period.metrics["eps_diluted"]
        if metric.status != "ready":
            continue
        single_source = len(metric.selected_sources) == 1
        if not approved or not single_source:
            mark_eps_for_review(metric)
            continue
        source = metric.selected_sources[0]
        if source.source_cik not in shared_basis_issuers:
            mark_eps_for_review(metric)
            continue
        # This rule is approved for the exact frozen sources above, not arbitrary future filings.
        apply_share_basis(metric, ticker, policy, LATEST_VIEW_NOTE)
    return result


def apply_share_basis(metric, ticker, policy, view_note):
    """Convert one single-source EPS value in place to the policy basis date.

    Only splits after the source filing date apply: earlier ones are already
    reflected in the reported value.
    """
    source = metric.selected_sources[0]
    pending = splits_after(policy, ticker, source.filed)
    ratio = share_count_ratio(pending)
    reported = metric.value
    metric.value = adjusted_eps(reported, ratio)
    metric.eps_share_basis = EpsShareBasis(
        as_of=policy["basis_date"],
        reported_value=reported,
        new_shares=ratio.numerator,
        old_shares=ratio.denominator,
        applied_splits=pending,
    )
    metric.selection_note = (metric.selection_note or "") + (
        f" Normalized share-count basis: {policy['basis_date']}. "
        "Cash dividends and spin-off price conversions are excluded. " + view_note
    )
    if pending:
        metric.calculation = f"Reported EPS × {ratio.denominator} / {ratio.numerator}"
