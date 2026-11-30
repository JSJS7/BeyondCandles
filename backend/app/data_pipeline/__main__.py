"""Command-line entry point for reproducible price and SEC data preparation."""

import argparse
import json
import sys
from datetime import date

import psycopg
from sqlalchemy.exc import SQLAlchemyError

# Every command, in the order of the help text.
COMMANDS = (
    "fetch-prices",
    "prepare-prices",
    "replace-prices",
    "restore-prices",
    "validate-prices",
    "import-prices",
    "audit-prices",
    "fetch-sec",
    "resolve-sec",
    "audit-sec",
    "audit-sec-history",
    "review-revenue",
    "review-net-income",
    "review-eps",
    "review-eps-splits",
    "approve-eps-splits",
    "review-equity",
    "review-operating-cash-flow",
    "review-sec-periods",
    "review-versions",
    "review-preferred-equity",
    "review-sic-codes",
    "import-sec",
    "build-history",
    "check-documents",
    "check-automatic",
    "control-documents",
    "check-identities",
    "check-invariants",
    "check-ratios",
    "save-screener-grid",
    "compare-screener-grid",
    "save-backtest",
    "export-static",
    "inspect-db",
    "verify-db",
)

# Commands that only read sources and publish JSON files, so a --check run can hold
# their writes and compare them with the files on disk.
CHECKABLE_COMMANDS = (
    "audit-sec",
    "audit-sec-history",
    "review-revenue",
    "review-net-income",
    "review-eps",
    "review-eps-splits",
    "approve-eps-splits",
    "review-equity",
    "review-operating-cash-flow",
    "review-sec-periods",
    "review-versions",
    "review-preferred-equity",
    "review-sic-codes",
    "save-backtest",
)


def run_command(args):
    """Run one pipeline command and return its result document."""
    if args.command == "fetch-prices":
        from .benjaminpo import fetch_prices

        result = fetch_prices()
    elif args.command == "prepare-prices":
        from .benjaminpo import prepare_prices

        _, _, result = prepare_prices()
    elif args.command == "replace-prices":
        from .price_replacement import replace_prices

        result = replace_prices(args.expected_price_fingerprint)
    elif args.command == "restore-prices":
        from .price_replacement import restore_prices

        result = restore_prices(args.backup, args.expected_price_fingerprint)
    elif args.command == "validate-prices":
        from .prices import validate_prices

        _, _, result = validate_prices()
    elif args.command == "import-prices":
        from .prices import import_prices

        result = import_prices()
    elif args.command == "audit-prices":
        from app.data_pipeline.price_audit import audit_prices

        result = audit_prices(fetch=args.fetch)
    elif args.command == "fetch-sec":
        from .sec_catalogue import fetch_all_sec

        result = fetch_all_sec(args.refresh)
    elif args.command == "resolve-sec":
        from .identifiers import resolve_sec

        result = resolve_sec()
    elif args.command == "audit-sec":
        from .sec import audit_sec

        result = audit_sec()
    elif args.command == "audit-sec-history":
        from app.data_pipeline.sec import audit_history

        result = audit_history()
    elif args.command == "import-sec":
        from .sec import import_sec

        result = import_sec()
    elif args.command == "build-history":
        from .metric_history_build import build_history

        result = build_history()
    elif args.command == "review-equity":
        from .equity_review import review_equity

        result = review_equity(fetch=args.fetch)
    elif args.command == "review-operating-cash-flow":
        from .operating_cash_flow_review import review_cash_flow

        result = review_cash_flow(fetch=args.fetch)
    elif args.command == "review-eps-splits":
        from .eps_splits_review import review_eps_splits

        result = review_eps_splits()
    elif args.command == "approve-eps-splits":
        from .eps_splits_review import approve_eps_splits

        result = approve_eps_splits(args.approved_through)
    elif args.command == "review-eps":
        from .eps_review import review_eps

        result = review_eps(fetch=args.fetch)
    elif args.command == "review-net-income":
        from .net_income_review import review_net_income

        result = review_net_income(fetch=args.fetch)
    elif args.command == "review-revenue":
        from .revenue_review import review_revenue

        result = review_revenue(fetch=args.fetch)
    elif args.command == "review-sec-periods":
        from .fiscal_periods_review import review_fiscal_periods

        result = review_fiscal_periods(fetch=args.fetch)
    elif args.command == "review-versions":
        from .version_reviews import review_versions

        result = review_versions(fetch=args.fetch)
    elif args.command == "review-preferred-equity":
        from .preferred_equity import review_preferred_equity

        result = review_preferred_equity(fetch_missing=args.fetch)
    elif args.command == "review-sic-codes":
        from .sic_codes_review import review_sic_codes

        result = review_sic_codes()
    elif args.command == "check-documents":
        from .document_check import check_documents

        result = check_documents(fetch_missing=args.fetch)
    elif args.command == "check-automatic":
        from .document_check import check_automatic

        result = check_automatic(fetch_missing=args.fetch)
    elif args.command == "control-documents":
        from .document_check import control_documents

        result = control_documents()
    elif args.command == "check-identities":
        from .identity_checks import check_identities

        result = check_identities()
    elif args.command == "check-invariants":
        from .invariant_checks import check_invariants

        result = check_invariants()
    elif args.command == "check-ratios":
        from .ratio_reference import check_ratios

        result = check_ratios()
    elif args.command == "save-screener-grid":
        from .screener_grid import save_screener_grid

        result = save_screener_grid()
    elif args.command == "compare-screener-grid":
        from .screener_grid import compare_screener_grid

        result = compare_screener_grid()
    elif args.command == "save-backtest":
        from .backtest_result import save_backtest

        result = save_backtest()
    elif args.command == "export-static":
        from .static_export import export_static

        result = export_static(check=args.check, check_all=args.all)
    elif args.command == "inspect-db":
        from .verification import inspect_db

        result = inspect_db()
    elif args.command == "verify-db":
        from .verification import verify_db

        result = verify_db()
    else:
        # A command listed in COMMANDS without a branch here must not run another one.
        raise ValueError(f"Command has no implementation: {args.command}")
    return result


def argument_parser():
    parser = argparse.ArgumentParser(
        description="BeyondCandles reproducible data preparation"
    )
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument(
        "--fetch",
        action="store_true",
        help="Download missing review evidence; otherwise use the local cache",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Fetch a new SEC cache index; retain old response files",
    )
    parser.add_argument(
        "--expected-price-fingerprint",
        help="Verified fingerprint of the stored prices before replacement or restore",
    )
    parser.add_argument("--backup", help="Full CSV backup created by replace-prices")
    parser.add_argument(
        "--approved-through",
        type=date.fromisoformat,
        help=(
            "Last period end covered by the current EPS split approvals; "
            "approve-eps-splits requires it"
        ),
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help=(
            "Write nothing; compare the files a review or audit would publish with "
            "the files on disk and fail if any differs beyond its run timestamp"
        ),
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help=(
            "With export-static --check: compare the screener of every session, not only "
            "the last session of each month, and verify the database (about 13 min; "
            "before a deploy)"
        ),
    )
    return parser


def check_arguments(parser, args):
    """Stop with a usage error when the options do not fit the command."""
    # export-static compares its own files; the other commands hold their JSON writes.
    checkable = (*CHECKABLE_COMMANDS, "export-static")
    if args.check and args.command not in checkable:
        parser.error("--check works only with: " + ", ".join(checkable))
    if args.all and not (args.command == "export-static" and args.check):
        parser.error("--all works only with export-static --check")
    if args.check and (args.fetch or args.refresh):
        parser.error("--check reads the local cache only; omit --fetch and --refresh")
    if args.command == "approve-eps-splits" and args.approved_through is None:
        parser.error("approve-eps-splits requires --approved-through YYYY-MM-DD")


def command_summary(command, result):
    """The part of a command's result printed on the console."""
    if command == "import-sec":
        companies = result["companies"].values()
        facts = sum(company["facts"] for company in companies)
        inserted = sum(company["inserted"] for company in companies)
        return {
            "status": "completed",
            "companies": len(result["companies"]),
            "facts": facts,
            "inserted": inserted,
            "unchanged": facts - inserted,
            "history_updated": sum(company["history_updated"] for company in companies),
            "metric_versions": result["history"]["versions"],
            "metric_history_fingerprint": result["history"]["fingerprint"],
        }
    if command in ("audit-sec", "audit-sec-history", "review-revenue"):
        summary = {
            "status": result["status"],
            "companies": len(result["companies"]),
            "reports": "data/processed/",
        }
        if command == "review-revenue":
            summary["approved_periods"] = result["totals"]["approved_periods"]
            summary["unresolved_cases"] = result["totals"]["issues"]
        return summary
    if command == "review-equity":
        summary = {key: value for key, value in result.items() if key != "issues"}
        summary["report"] = "data/processed/sec-equity-report.json"
        return summary
    return dict(result)


def exit_code(command, result, comparison):
    """0 when the command succeeded and, with --check, published nothing new; else 1."""
    if comparison is not None:
        # A check compares published files; a known gap is recorded in them, so
        # an unchanged gap passes and a new or changed one is a changed file.
        # needs_review still fails: some commands report it without writing a
        # file (review-eps-splits never writes; review-sec-periods stops first).
        if comparison["changed"] or result.get("status") == "needs_review":
            return 1
        return 0
    if result.get("status") in ("needs_review", "completed_with_gaps"):
        return 1
    if command == "export-static" and result.get("status") == "changed":
        return 1
    return 0


def main():
    parser = argument_parser()
    args = parser.parse_args()
    check_arguments(parser, args)

    try:
        comparison = None
        if args.check and args.command != "export-static":
            from .source_files import held_writes

            with held_writes() as comparison:
                result = run_command(args)
        else:
            result = run_command(args)

        summary = command_summary(args.command, result)
        if comparison is not None:
            summary["check"] = comparison
        print(json.dumps(summary, indent=2, default=str))
        return exit_code(args.command, result, comparison)
    except (ValueError, OSError) as exc:
        print(f"Data preparation failed: {exc}", file=sys.stderr)
        return 1
    except (SQLAlchemyError, psycopg.Error) as exc:
        # Driver messages can embed connection configuration; do not print them.
        # Other unexpected errors propagate with a traceback for diagnosis.
        error_message = (
            f"Data preparation failed ({type(exc).__name__}). "
            "Check local database availability and migrations."
        )
        print(error_message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    exit_code = main()
    raise SystemExit(exit_code)
