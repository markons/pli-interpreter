"""Unit tests for pli/values.py: the scalar value algebra, tested
through its interface (convert / operate / unary / compare) with no
PL/I program and no interpreter.

    python tests/test_values.py      (or: python -m unittest discover tests)
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pli.values import (BitStr, PLICondition, PLIError, DISABLED,  # noqa: E402
                        Pointer, convert, operate, arith, unary, compare,
                        to_number, to_string, is_true)
from pli.fixeddec import FixedDec                                  # noqa: E402


class D:
    """Minimal stand-in for interpreter.Decl (convert reads only these)."""
    def __init__(self, base, prec=None, length=None, varying=False):
        self.base, self.prec, self.length, self.varying = \
            base, prec, length, varying


class Convert(unittest.TestCase):
    def test_fixed_truncates_toward_zero(self):
        self.assertEqual(convert(7.9, D("FIXED", (5, 0))), 7)
        self.assertEqual(convert(-7.9, D("FIXED", (5, 0))), -7)

    def test_fixed_size_condition(self):
        with self.assertRaises(PLICondition) as cm:
            convert(123456, D("FIXED", (5, 0)))
        self.assertEqual(cm.exception.name, "SIZE")

    def test_nosize_truncates_silently(self):
        DISABLED.add("SIZE")
        try:
            self.assertEqual(convert(123456, D("FIXED", (5, 0))), 23456)
        finally:
            DISABLED.discard("SIZE")

    def test_fixed_decimal_exact(self):
        v = convert("19.99", D("FIXED", (5, 2)))
        self.assertIsInstance(v, FixedDec)
        self.assertEqual(str(v), "19.99")

    def test_decimal_text_is_exact(self):
        # regression: text went through float and lost a unit
        # ('19.99' -> 19.98, GET LIST 0.29 -> 0.28)
        dec = D("FIXED", (7, 2))
        for text, want in (("0.29", "0.29"), ("-0.29", "-0.29"),
                           (" 19.99 ", "19.99"), ("1.239", "1.23"),
                           (".5", "0.50"), ("7", "7.00")):
            self.assertEqual(str(convert(text, dec)), want, text)

    def test_decimal_text_too_big_raises_size(self):
        with self.assertRaises(PLICondition) as cm:
            convert("123456.78", D("FIXED", (7, 2)))
        self.assertEqual(cm.exception.name, "SIZE")

    def test_char_pads_and_truncates(self):
        self.assertEqual(convert("AB", D("CHAR", length=4)), "AB  ")
        self.assertEqual(convert("ABCDEF", D("CHAR", length=4)), "ABCD")
        self.assertEqual(convert("AB", D("CHAR", length=4, varying=True)),
                         "AB")

    def test_bit_pads_with_zeros(self):
        self.assertEqual(convert(BitStr("1"), D("BIT", length=3)), "100")

    def test_conversion_condition_carries_onsource_and_onchar(self):
        with self.assertRaises(PLICondition) as cm:
            convert("12X4", D("FIXED", (5, 0)))
        c = cm.exception
        self.assertEqual((c.name, c.source, c.char), ("CONVERSION", "12X4", "X"))


class Operate(unittest.TestCase):
    def test_integer_division_exact_or_float(self):
        self.assertEqual(operate("SLASH", 6, 3, 1), 2)
        self.assertEqual(operate("SLASH", 7, 2, 1), 3.5)

    def test_zerodivide(self):
        with self.assertRaises(PLICondition) as cm:
            operate("SLASH", 1, 0, 42)
        self.assertEqual(cm.exception.name, "ZERODIVIDE")
        self.assertIn("line 42", cm.exception.msg)

    def test_fixeddec_mixes_with_float_as_float(self):
        r = operate("PLUS", FixedDec(1999, 5, 2), 0.5, 1)
        self.assertIsInstance(r, float)

    def test_concat_bits_stays_bits(self):
        r = operate("CONCAT", BitStr("10"), BitStr("1"), 1)
        self.assertIsInstance(r, BitStr)
        self.assertEqual(r, "101")

    def test_concat_number_stringifies(self):
        self.assertEqual(operate("CONCAT", "L00", 7, 1), "L007")

    def test_bit_and_or_pad_shorter(self):
        self.assertEqual(operate("AND", BitStr("11"), BitStr("1"), 1), "10")
        self.assertEqual(operate("OR", BitStr("01"), BitStr("1"), 1), "11")

    def test_fast_and_general_paths_agree(self):
        # operate() short-cuts plain int/float; the general functions
        # must give the same answer for the same operands
        for a, b in ((3, 4), (2.5, 1), (-1, -1.0)):
            for op in ("PLUS", "MINUS", "STAR"):
                self.assertEqual(operate(op, a, b, 1), arith(op, a, b, 1))
            for op in ("EQ", "NE", "LT", "LE", "GT", "GE"):
                self.assertEqual(operate(op, a, b, 1), compare(op, a, b))


class UnaryAndCompare(unittest.TestCase):
    def test_not_flips_bits(self):
        self.assertEqual(unary("NOT", BitStr("1010")), "0101")

    def test_minus(self):
        self.assertEqual(unary("MINUS", "5"), -5)

    def test_char_compare_pads_with_blanks(self):
        self.assertEqual(compare("EQ", "AB", "AB   "), "1")

    def test_pointer_only_eq_ne(self):
        p = Pointer(None)
        self.assertEqual(compare("EQ", p, Pointer(None)), "1")
        with self.assertRaises(PLIError):
            compare("LT", p, p)

    def test_complex_only_eq_ne(self):
        self.assertEqual(compare("EQ", 3 + 4j, 3 + 4j), "1")
        with self.assertRaises(PLIError):
            compare("LT", 1j, 2j)


class Coercions(unittest.TestCase):
    def test_to_number(self):
        self.assertEqual(to_number(" 42 "), 42)
        self.assertEqual(to_number(BitStr("101")), 5)
        self.assertEqual(to_number(""), 0)

    def test_to_string_float_integral(self):
        self.assertEqual(to_string(3.0), "3")
        self.assertEqual(to_string(3 + -4j), "3-4I")

    def test_is_true(self):
        self.assertTrue(is_true(BitStr("010")))
        self.assertFalse(is_true(BitStr("000")))
        self.assertFalse(is_true("ABC"))


if __name__ == "__main__":
    unittest.main()
