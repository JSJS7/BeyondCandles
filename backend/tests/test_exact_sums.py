import unittest
from decimal import Decimal

from app.exact_sums import exact_sum, exact_weighted_sum


class ExactSumTests(unittest.TestCase):
    def test_sum_keeps_every_stored_digit(self):
        """Adding amounts must not round digits beyond Decimal's default 28.

        A NUMERIC(38, 10) amount can have 35 significant digits; the default context would
        round this sum in its last digits without any error.
        """
        amounts = [
            Decimal("9876543210987654321098765.1234567890"),
            Decimal("1000.0000000001"),
        ]

        total = exact_sum(amounts)

        self.assertEqual(total, Decimal("9876543210987654321099765.1234567891"))

    def test_weighted_sum_forms_products_with_every_digit(self):
        """A coefficient of -1 must subtract the whole amount, not one rounded to 28 digits.

        The product is formed inside the wider context, so a long amount keeps its last
        digits before it is added.
        """
        terms = [
            (Decimal("1234567890123456789012345678.1234567890"), 1),
            (Decimal("1234567890123456789012345678.1234567889"), "-1"),
        ]

        total = exact_weighted_sum(terms)

        self.assertEqual(total, Decimal("0.0000000001"))

    def test_empty_sums_are_zero(self):
        """A rule without components adds up to zero rather than failing."""
        self.assertEqual(exact_sum([]), Decimal(0))
        self.assertEqual(exact_weighted_sum([]), Decimal(0))


if __name__ == "__main__":
    unittest.main()
