#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0

"""Unit tests for preserving table cell scalar types during interactive edits."""

import unittest

import pytest

from visdom.utils.shared_utils import parse_table_cell_value

pytestmark = pytest.mark.unit


class TestParseTableCellValue(unittest.TestCase):
    def test_scalars_preserve_native_types(self):
        cases = [
            ("42", 42, int),
            ("0", 0, int),
            ("-17", -17, int),
            (" 42 ", 42, int),
            ("3.5", 3.5, float),
            ("-0.25", -0.25, float),
            ("1e-3", 0.001, float),
            ("true", True, bool),
            ("false", False, bool),
            ("null", None, type(None)),
        ]
        for raw, expected, expected_type in cases:
            with self.subTest(raw=raw):
                result = parse_table_cell_value(raw)
                self.assertEqual(result, expected)
                self.assertIs(type(result), expected_type)

    def test_strings_and_leading_zero_identifiers_stay_strings(self):
        cases = [
            "hello",
            "True",
            "False",
            "None",
            '"hello"',
            '"42"',
            "'hello'",
            "",
            "   ",
            "007",
            "0123",
            "-0123",
            "NaN",
            "Infinity",
            "-Infinity",
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                result = parse_table_cell_value(raw)
                self.assertEqual(result, raw)
                self.assertIs(type(result), str)

    def test_explicit_apostrophe_escape_forces_literal_string(self):
        cases = [
            ("'42", "42"),
            ("'3.5", "3.5"),
            ("'true", "true"),
            ("'false", "false"),
            ("'null", "null"),
            ("''42", "'42"),
            ("''true", "'true"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                result = parse_table_cell_value(raw)
                self.assertEqual(result, expected)
                self.assertIs(type(result), str)

    def test_already_native_values_pass_through(self):
        for val in (42, 3.5, True, False, None):
            with self.subTest(val=val):
                result = parse_table_cell_value(val)
                self.assertEqual(result, val)
                self.assertIs(type(result), type(val))
        self.assertEqual(parse_table_cell_value(float("nan")), "nan")
