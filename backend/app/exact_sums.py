"""Add reported amounts without losing digits.

The database stores amounts as NUMERIC(38, 10), so an amount can have 38 significant
digits. Python's default decimal context keeps 28, and a sum or a product beyond that is
rounded without any error. Every value calculated from several reported positions (bank
revenue, parent net income, parent equity, capex from two lines) is therefore added here
with 50 digits, more than any stored amount has.
"""

from decimal import Decimal, localcontext

PRECISION_DIGITS = 50


def exact_sum(amounts):
    """The sum of decimal amounts, with every digit kept."""
    with localcontext() as context:
        context.prec = PRECISION_DIGITS
        return sum(amounts, Decimal(0))


def exact_weighted_sum(terms):
    """The sum of (amount, coefficient) terms, with every digit kept.

    A coefficient is +1 or -1 in the reviewed rules (net interest income plus other
    income, group equity minus noncontrolling interests). The products are formed inside
    the wider context too, so a coefficient never rounds the amount it multiplies.
    """
    with localcontext() as context:
        context.prec = PRECISION_DIGITS
        total = Decimal(0)
        for amount, coefficient in terms:
            total += amount * Decimal(coefficient)
        return total
