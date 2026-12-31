#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for the experiments query parser.

The query language turns a human string such as ``lr < 0.01 AND acc > 90``
into a predicate tree that is evaluated against a plain ``dict``. These tests
cover tokenising, the full grammar (comparisons, AND/OR precedence, nested
parentheses), type-aware casting (numeric vs string vs bool), the ``contains``
operator, malformed input, the length/depth limits enforced at the parse
boundary, injection-style strings (which must be inert), and the
:func:`build_record` bridge from a real :class:`Experiment`.
"""

import unittest

import pytest

from visdom.experiments import (
    Experiment,
    MAX_QUERY_DEPTH,
    MAX_QUERY_LENGTH,
    Query,
    QueryParseError,
    build_record,
    parse_query,
)
from visdom.experiments.query import (
    And,
    Comparison,
    Or,
    latest_metric_values,
    tokenize,
)

pytestmark = pytest.mark.unit


def match(text, record):
    """Parse ``text`` and evaluate it against ``record`` in one step."""
    return parse_query(text).matches(record)


class TestTokenizer(unittest.TestCase):
    """The tokeniser classifies numbers, strings, ops and keywords."""

    def test_numbers_int_vs_float(self):
        self.assertEqual(tokenize("3")[0].value, 3)
        self.assertIsInstance(tokenize("3")[0].value, int)
        self.assertEqual(tokenize("3.5")[0].value, 3.5)
        self.assertIsInstance(tokenize("3.5")[0].value, float)
        self.assertEqual(tokenize("1e3")[0].value, 1000.0)
        self.assertIsInstance(tokenize("1e3")[0].value, float)

    def test_tokens_unpack_into_kind_value_and_position(self):
        """Callers unpack tokens, so a number must not carry extra fields."""
        kind, value, pos = tokenize("name contains 007")[2]
        self.assertEqual((kind, value, pos), ("NUMBER", 7, 14))

    def test_negative_number(self):
        toks = tokenize("acc > -0.5")
        self.assertEqual([t.kind for t in toks], ["IDENT", "OP", "NUMBER"])
        self.assertEqual(toks[2].value, -0.5)

    def test_quoted_strings_and_escapes(self):
        self.assertEqual(tokenize('"hello world"')[0].value, "hello world")
        self.assertEqual(tokenize("'single'")[0].value, "single")
        self.assertEqual(tokenize(r'"a\"b"')[0].value, 'a"b')
        self.assertEqual(tokenize(r'"line\nbreak"')[0].value, "line\nbreak")

    def test_operator_normalisation(self):
        self.assertEqual(tokenize("==")[0].value, "=")
        self.assertEqual(tokenize("!=")[0].value, "!=")
        self.assertEqual(tokenize("<=")[0].value, "<=")

    def test_keywords_are_case_insensitive(self):
        kinds = [t.kind for t in tokenize("a = 1 and b = 2 OR c = 3")]
        self.assertIn("AND", kinds)
        self.assertIn("OR", kinds)
        contains = tokenize("name Contains x")[1]
        self.assertEqual((contains.kind, contains.value), ("OP", "contains"))

    def test_unexpected_character_raises(self):
        with self.assertRaises(QueryParseError):
            tokenize("a = 1 @ b")


class TestComparisons(unittest.TestCase):
    """Individual comparison operators against numeric and string fields."""

    def setUp(self):
        self.record = {"lr": 0.01, "acc": 92.5, "name": "resnet50", "epochs": 10}

    def test_less_than(self):
        self.assertTrue(match("lr < 0.05", self.record))
        self.assertFalse(match("lr < 0.001", self.record))

    def test_all_ordering_operators(self):
        self.assertTrue(match("acc > 90", self.record))
        self.assertTrue(match("acc >= 92.5", self.record))
        self.assertTrue(match("acc <= 92.5", self.record))
        self.assertFalse(match("acc < 92.5", self.record))
        self.assertTrue(match("epochs = 10", self.record))
        self.assertTrue(match("epochs != 5", self.record))

    def test_equality_is_type_aware(self):
        self.assertTrue(match("epochs = 10", {"epochs": "10"}))
        self.assertTrue(match("lr = 0.010", {"lr": 0.01}))
        self.assertFalse(match("lr = 0.02", {"lr": 0.01}))

    def test_string_equality_exact(self):
        self.assertTrue(match("name = resnet50", self.record))
        self.assertFalse(match("name = resnet", self.record))

    def test_string_ordering_is_lexicographic(self):
        self.assertTrue(match("name > abc", {"name": "xyz"}))
        self.assertFalse(match("name < abc", {"name": "xyz"}))

    def test_missing_field_never_matches(self):
        self.assertFalse(match("missing = 1", self.record))
        self.assertFalse(match("missing != 1", self.record))
        self.assertFalse(match("missing contains x", self.record))

    def test_non_numeric_field_vs_numeric_literal(self):
        self.assertFalse(match("name > 5", {"name": "abc"}))


class TestBooleans(unittest.TestCase):
    """Unquoted true/false parse as booleans and cast type-aware."""

    def test_bool_literals(self):
        self.assertTrue(match("amp = true", {"amp": True}))
        self.assertTrue(match("amp = false", {"amp": False}))
        self.assertFalse(match("amp = true", {"amp": False}))

    def test_bool_from_string_field(self):
        self.assertTrue(match("amp = true", {"amp": "true"}))
        self.assertTrue(match("amp = false", {"amp": "False"}))

    def test_number_literal_does_not_match_bool(self):
        self.assertFalse(match("amp = 1", {"amp": True}))


class TestContains(unittest.TestCase):
    """The contains operator does substring / membership matching."""

    def test_substring(self):
        self.assertTrue(match("name contains res", {"name": "resnet"}))
        self.assertFalse(match("name contains xyz", {"name": "resnet"}))

    def test_quoted_substring_with_space(self):
        self.assertTrue(match('desc contains "big model"', {"desc": "a big model"}))

    def test_list_membership(self):
        self.assertTrue(match("tags contains vision", {"tags": ["vision", "nlp"]}))
        self.assertFalse(match("tags contains audio", {"tags": ["vision", "nlp"]}))

    def test_numeric_substring(self):
        self.assertTrue(match("name contains 50", {"name": "resnet50"}))

    def test_text_is_searched_for_a_number_as_it_was_typed(self):
        """``1e-4`` looks for those characters, not for ``0.0001``."""
        self.assertTrue(match("name contains 1e-4", {"name": "bert-lr1e-4"}))
        self.assertFalse(match("name contains 1e-4", {"name": "bert-lr0.0001"}))
        self.assertTrue(match("name contains 007", {"name": "run-007"}))
        self.assertFalse(match("name contains 007", {"name": "run-1750"}))
        self.assertTrue(match("name contains 0.10", {"name": "drop-0.10"}))

    def test_text_is_searched_for_a_bool_as_it_was_typed(self):
        self.assertTrue(match("name contains true", {"name": "true-baseline"}))
        self.assertTrue(match("name contains False", {"name": "False-start"}))

    def test_unquoted_true_still_finds_the_text_True(self):
        self.assertTrue(match("amp contains true", {"amp": "True"}))
        self.assertFalse(match("amp contains true", {"amp": "False"}))

    def test_unquoted_false_still_finds_the_text_False(self):
        self.assertTrue(match("amp contains false", {"amp": "False"}))
        self.assertFalse(match("amp contains false", {"amp": "True"}))

    def test_a_quoted_bool_is_searched_literally(self):
        self.assertFalse(match('amp contains "true"', {"amp": "True"}))
        self.assertFalse(match('amp contains "false"', {"amp": "False"}))

    def test_a_comparison_built_directly_needs_no_text(self):
        """Python refuses to print an int this long, so only ``contains`` may try."""
        big = 10**5000
        self.assertTrue(Comparison("x", "=", big).matches({"x": big}))
        self.assertTrue(Comparison("name", "contains", 7).matches({"name": "run-7"}))

    def test_other_values_are_still_searched_for_the_parsed_literal(self):
        """A stored number has no spelling, so ``1e-4`` still finds ``0.0001``."""
        self.assertTrue(match("lr contains 1e-4", {"lr": 0.0001}))
        self.assertTrue(match("amp contains true", {"amp": True}))
        self.assertTrue(match("sizes contains 1e1", {"sizes": [10.0, 20.0]}))


class TestLogicAndPrecedence(unittest.TestCase):
    """AND binds tighter than OR; parentheses override precedence."""

    def setUp(self):
        self.record = {"lr": 0.01, "acc": 92.5, "status": "finished"}

    def test_and(self):
        self.assertTrue(match("lr < 0.05 AND acc > 90", self.record))
        self.assertFalse(match("lr < 0.05 AND acc > 99", self.record))

    def test_or(self):
        self.assertTrue(match("lr > 1 OR acc > 90", self.record))
        self.assertFalse(match("lr > 1 OR acc > 99", self.record))

    def test_and_binds_tighter_than_or(self):
        record = {"a": 0, "b": 1, "c": 1}
        node = parse_query("a = 1 AND b = 1 OR c = 1")
        self.assertIsInstance(node, Or)
        self.assertIsInstance(node.children[0], And)
        self.assertTrue(node.matches(record))
        self.assertFalse(node.matches({"a": 0, "b": 1, "c": 0}))

    def test_parentheses_override(self):
        record = {"a": 0, "b": 1, "c": 1}
        self.assertFalse(match("a = 1 AND (b = 1 OR c = 1)", record))
        self.assertTrue(match("(a = 1 OR b = 1) AND c = 1", record))

    def test_nested_parentheses(self):
        record = {"a": 1, "b": 0, "c": 1, "d": 1}
        self.assertTrue(match("a = 1 AND ((b = 1 OR c = 1) AND d = 1)", record))

    def test_chained_and(self):
        node = parse_query("a = 1 AND b = 1 AND c = 1")
        self.assertIsInstance(node, And)
        self.assertEqual(len(node.children), 3)
        self.assertTrue(node.matches({"a": 1, "b": 1, "c": 1}))
        self.assertFalse(node.matches({"a": 1, "b": 1, "c": 0}))


class TestSingleComparisonAst(unittest.TestCase):
    """A lone comparison is not needlessly wrapped in And/Or."""

    def test_lone_comparison_shape(self):
        node = parse_query("lr < 0.01")
        self.assertIsInstance(node, Comparison)
        self.assertEqual((node.key, node.op, node.value), ("lr", "<", 0.01))

    def test_dotted_key_preserved(self):
        node = parse_query("tag.owner = alice")
        self.assertEqual(node.key, "tag.owner")


class TestMalformedInput(unittest.TestCase):
    """Malformed queries raise QueryParseError, never crash or silently pass."""

    def test_empty_query(self):
        for text in ("", "   "):
            with self.assertRaises(QueryParseError):
                parse_query(text)

    def test_missing_operator(self):
        with self.assertRaises(QueryParseError):
            parse_query("lr 0.01")

    def test_missing_value(self):
        with self.assertRaises(QueryParseError):
            parse_query("lr <")

    def test_missing_key(self):
        with self.assertRaises(QueryParseError):
            parse_query("< 0.01")

    def test_trailing_tokens(self):
        with self.assertRaises(QueryParseError):
            parse_query("lr < 0.01 0.02")

    def test_dangling_boolean_operator(self):
        with self.assertRaises(QueryParseError):
            parse_query("lr < 0.01 AND")

    def test_unbalanced_parentheses(self):
        with self.assertRaises(QueryParseError):
            parse_query("(lr < 0.01")
        with self.assertRaises(QueryParseError):
            parse_query("lr < 0.01)")

    def test_empty_parentheses(self):
        with self.assertRaises(QueryParseError):
            parse_query("()")

    def test_reserved_word_as_bare_value(self):
        with self.assertRaises(QueryParseError):
            parse_query("owner = and")

    def test_reserved_word_as_bare_field_name(self):
        """A field named exactly after a keyword reads as an operator, not a name."""
        for text in ("and = 5", "or = 1", "contains = 7"):
            with self.assertRaises(QueryParseError):
                parse_query(text)

    def test_reserved_field_name_is_reachable_when_namespaced(self):
        """The namespaced key is the way to query such a field."""
        record = {"param.and": 5, "metric.contains": 7, "tag.or": "alice"}
        self.assertTrue(match("param.and = 5", record))
        self.assertTrue(match("metric.contains = 7", record))
        self.assertTrue(match("tag.or = alice", record))

    def test_names_merely_starting_with_a_keyword_are_ordinary(self):
        """Only a whole token is reserved, so ``and_steps`` needs no escaping."""
        record = {"and_steps": 5, "containsX": 1}
        self.assertTrue(match("and_steps = 5 AND containsX = 1", record))


class TestQuotedFieldNames(unittest.TestCase):
    """A field name that is not a plain identifier is written in quotes."""

    def test_names_that_are_not_identifiers(self):
        for name in ("Train Loss", "val/loss", "train-rmse", "top 5 (%)", "précision"):
            for quote in ('"', "'"):
                with self.subTest(name=name, quote=quote):
                    text = quote + name + quote + " < 0.5"
                    self.assertTrue(match(text, {name: 0.2}))
                    self.assertFalse(match(text, {name: 0.9}))
                    self.assertFalse(match(text, {"other": 0.2}))

    def test_quoted_identifier_is_the_same_as_bare(self):
        node = parse_query('"lr" < 0.01')
        self.assertIsInstance(node, Comparison)
        self.assertEqual((node.key, node.op, node.value), ("lr", "<", 0.01))

    def test_keywords_and_literals_are_names_when_quoted(self):
        for name in ("and", "OR", "contains", "true", "3"):
            with self.subTest(name=name):
                self.assertTrue(match('"{0}" = 5'.format(name), {name: 5}))

    def test_escaped_quote_in_a_name(self):
        self.assertTrue(match(r'"a \"b\"" = 1', {'a "b"': 1}))

    def test_every_operator_and_a_quoted_value(self):
        record = {"run note": "first try", "val/loss": 0.2}
        self.assertTrue(match('"run note" contains "try"', record))
        self.assertTrue(match('"run note" = "first try"', record))
        self.assertTrue(match('"val/loss" != 0.3', record))

    def test_inside_groups_and_boolean_operators(self):
        text = 'lr = 0.1 AND ("val/loss" < 0.5 OR "Train Loss" < 0.5)'
        # Each side of the OR decides the result once, and neither side does.
        for val_loss, train_loss, expected in (
            (0.2, 0.9, True),
            (0.9, 0.2, True),
            (0.9, 0.9, False),
        ):
            with self.subTest(val_loss=val_loss, train_loss=train_loss):
                record = {"val/loss": val_loss, "Train Loss": train_loss, "lr": 0.1}
                self.assertEqual(match(text, record), expected)
                self.assertFalse(match(text, dict(record, lr=0.2)))

    def test_namespaced_name_disambiguates(self):
        exp = Experiment(env_id="env")
        exp.set_param("val/loss", "mse")
        exp.add_metric("val/loss", 0.2)
        record = build_record(exp)
        self.assertTrue(match('"metric.val/loss" < 0.5', record))
        self.assertTrue(match('"param.val/loss" = mse', record))

    def test_quoted_name_alone_or_unterminated_is_rejected(self):
        for text in (
            '"Train Loss"',
            '"Train Loss" <',
            '"Train Loss < 0.5',
            '"a" "b" < 1',
        ):
            with self.subTest(text=text), self.assertRaises(QueryParseError):
                parse_query(text)

    def test_number_is_still_not_a_field_name(self):
        with self.assertRaises(QueryParseError):
            parse_query("3 < 5")


class TestParseLimits(unittest.TestCase):
    """Oversized queries are rejected at the boundary, not parsed into work."""

    def test_query_at_the_length_limit_is_accepted(self):
        padding = "x" * (MAX_QUERY_LENGTH - len("name = "))
        text = "name = " + padding
        self.assertEqual(len(text), MAX_QUERY_LENGTH)
        self.assertTrue(parse_query(text).matches({"name": padding}))

    def test_query_over_the_length_limit_is_rejected(self):
        text = "name = " + "x" * MAX_QUERY_LENGTH
        with self.assertRaises(QueryParseError) as ctx:
            parse_query(text)
        self.assertIn(str(MAX_QUERY_LENGTH), str(ctx.exception))

    def test_length_limit_applies_to_the_wrapper_and_tokenizer(self):
        text = "name = " + "x" * MAX_QUERY_LENGTH
        with self.assertRaises(QueryParseError):
            Query(text)
        with self.assertRaises(QueryParseError):
            tokenize(text)

    def test_nesting_at_the_depth_limit_is_accepted(self):
        text = "(" * MAX_QUERY_DEPTH + "lr < 0.01" + ")" * MAX_QUERY_DEPTH
        self.assertTrue(parse_query(text).matches({"lr": 0.001}))

    def test_nesting_over_the_depth_limit_is_rejected(self):
        depth = MAX_QUERY_DEPTH + 1
        text = "(" * depth + "lr < 0.01" + ")" * depth
        with self.assertRaises(QueryParseError) as ctx:
            parse_query(text)
        self.assertIn(str(MAX_QUERY_DEPTH), str(ctx.exception))

    def test_deep_nesting_within_length_limit_does_not_recurse_away(self):
        """A query that fits the length cap can still out-nest the interpreter."""
        depth = 1000
        text = "(" * depth + "lr < 0.01" + ")" * depth
        self.assertLessEqual(len(text), MAX_QUERY_LENGTH)
        with self.assertRaises(QueryParseError):
            parse_query(text)

    def test_sibling_groups_do_not_accumulate_depth(self):
        """Depth is nesting, not a count of parentheses seen."""
        text = " OR ".join("(lr < 0.01)" for _ in range(MAX_QUERY_DEPTH * 2))
        self.assertTrue(parse_query(text).matches({"lr": 0.001}))


class TestWideIntegers(unittest.TestCase):
    """An integer too wide for a float compares instead of raising.

    JSON bounds neither a stored number nor one written into a query, so both
    sides of a comparison can hold an integer with no float representation.
    ``float()`` does not saturate on one of those the way it does on an
    over-large string — it raises ``OverflowError`` — and nothing between the
    comparison and the request catches it, so the whole search answers 500.

    The sort path was already hardened against this
    (``store._is_number`` swallows the same ``OverflowError`` by design); these
    pin the filter path to the same standard, and pin the exactness that comes
    with not rounding through a float.
    """

    #: Wider than the ~1.8e308 a float can hold, and far inside MAX_QUERY_LENGTH.
    WIDE = 10**400

    def test_a_wide_literal_in_the_query_compares(self):
        """The literal reaches the comparison as an int; nothing casts it."""
        record = {"lr": 0.01}
        wide = str(self.WIDE)
        self.assertTrue(match("lr < " + wide, record))
        self.assertFalse(match("lr > " + wide, record))
        self.assertFalse(match("lr = " + wide, record))
        self.assertTrue(match("lr != " + wide, record))
        self.assertTrue(match("lr <= " + wide, record))
        self.assertFalse(match("lr >= " + wide, record))

    def test_a_wide_stored_value_compares(self):
        """A param can hold one too, and every operator must survive reading it."""
        record = {"steps": self.WIDE}
        self.assertTrue(match("steps > 1", record))
        self.assertFalse(match("steps < 1", record))
        self.assertFalse(match("steps = 1", record))
        self.assertTrue(match("steps != 1", record))

    def test_wide_on_both_sides(self):
        """Neither side is the one that has to be small."""
        record = {"steps": self.WIDE}
        self.assertTrue(match("steps = " + str(self.WIDE), record))
        self.assertTrue(match("steps < " + str(self.WIDE + 1), record))
        self.assertFalse(match("steps > " + str(self.WIDE + 1), record))

    def test_a_wide_value_is_not_rounded_into_a_false_match(self):
        """Two ints that differ past a float's mantissa stay different.

        Casting through ``float`` made this match: both sides land on the same
        1e20 once 53 bits of mantissa run out.
        """
        stored = 10**20
        self.assertFalse(match("steps = %d" % (stored + 1), {"steps": stored}))
        self.assertTrue(match("steps = %d" % stored, {"steps": stored}))
        self.assertTrue(match("steps < %d" % (stored + 1), {"steps": stored}))

    def test_an_integer_shaped_string_is_not_rounded_either(self):
        """A stored ``"100000000000000000001"`` keeps every digit.

        Read through ``float`` it lands on 1e20, so it matched the integer it
        differs from and failed to match the one it spells.
        """
        stored = {"steps": str(10**20 + 1)}
        self.assertTrue(match("steps = %d" % (10**20 + 1), stored))
        self.assertFalse(match("steps = %d" % 10**20, stored))
        self.assertFalse(match("steps < %d" % (10**20 + 1), stored))
        self.assertTrue(match("steps > %d" % 10**20, stored))

    def test_a_string_too_long_for_int_still_reads_as_a_number(self):
        """``int()`` refuses past ``sys.get_int_max_str_digits()``; ``float`` saturates."""
        self.assertTrue(match("steps > 1", {"steps": "9" * 5000}))
        self.assertTrue(match("steps = 1.5", {"steps": "1.5"}))
        self.assertTrue(match("steps < 1e999", {"steps": "1e5"}))

    def test_a_wide_value_still_answers_contains_and_string_compares(self):
        """The non-numeric operators were never the problem and stay put."""
        self.assertTrue(match("steps contains 1000", {"steps": self.WIDE}))
        self.assertFalse(match("name > 5", {"name": "abc"}))

    def test_ordinary_numbers_are_unaffected(self):
        """The cast that was removed did nothing else, so nothing else moves."""
        record = {"lr": 0.01, "acc": 92.5, "epochs": 10}
        self.assertTrue(match("lr < 0.05", record))
        self.assertTrue(match("acc >= 92.5", record))
        self.assertTrue(match("epochs = 10", record))
        self.assertTrue(match("epochs = 10", {"epochs": "10"}))
        self.assertTrue(match("lr = 0.010", {"lr": 0.01}))
        self.assertFalse(match("epochs = 10", {"epochs": True}))

    def test_an_over_large_float_literal_still_saturates(self):
        """A float-shaped literal overflows to inf rather than raising, as before."""
        self.assertTrue(match("lr < 1.0e999", {"lr": 0.01}))
        self.assertTrue(match("lr < 1e999", {"lr": "0.01"}))


class TestInjectionSafety(unittest.TestCase):
    """Injection-style payloads are inert: they parse to string literals or fail."""

    def test_sql_injection_is_a_string_literal(self):
        record = {"name": "resnet"}
        self.assertFalse(match("name = '1; DROP TABLE experiments'", record))
        self.assertTrue(
            match(
                "name = '1; DROP TABLE experiments'",
                {"name": "1; DROP TABLE experiments"},
            )
        )

    def test_python_expression_is_not_evaluated(self):
        self.assertTrue(
            match("cmd contains import", {"cmd": "__import__('os').system('x')"})
        )
        self.assertFalse(match("x = 2", {"x": "1+1"}))

    def test_unquoted_injection_fails_to_parse(self):
        with self.assertRaises(QueryParseError):
            parse_query("name = 1); DROP TABLE experiments; --")


class TestQueryWrapper(unittest.TestCase):
    """The Query convenience wrapper compiles once and filters many records."""

    def test_matches_and_filter(self):
        query = Query("acc > 90")
        records = [{"acc": 95}, {"acc": 80}, {"acc": 91}]
        self.assertEqual(list(query.filter(records)), [{"acc": 95}, {"acc": 91}])
        self.assertTrue(query.matches({"acc": 95}))

    def test_wrapper_reports_parse_error_eagerly(self):
        with self.assertRaises(QueryParseError):
            Query("broken <")


class TestBuildRecord(unittest.TestCase):
    """build_record flattens a real Experiment into a queryable dict."""

    def _experiment(self):
        exp = Experiment(env_id="run1", name="resnet-run", description="baseline")
        exp.set_param("lr", 0.01)
        exp.set_param("epochs", 30)
        exp.add_metric("acc", 88.0, step=1)
        exp.add_metric("acc", 92.5, step=2)
        exp.set_tag("owner", "alice")
        return exp

    def test_builtins_params_metrics_tags(self):
        record = build_record(self._experiment())
        self.assertEqual(record["status"], "running")
        self.assertEqual(record["name"], "resnet-run")
        self.assertEqual(record["lr"], 0.01)
        self.assertEqual(record["param.lr"], 0.01)
        self.assertEqual(record["acc"], 92.5)
        self.assertEqual(record["metric.acc"], 92.5)
        self.assertEqual(record["tag.owner"], "alice")
        self.assertEqual(record["owner"], "alice")

    def test_query_against_built_record(self):
        record = build_record(self._experiment())
        self.assertTrue(Query("lr < 0.05 AND acc > 90").matches(record))
        self.assertTrue(Query("status = running").matches(record))
        self.assertTrue(Query("name contains resnet").matches(record))
        self.assertTrue(Query("tag.owner = alice").matches(record))
        self.assertFalse(Query("epochs > 100").matches(record))

    def test_builtin_takes_precedence_over_bare_param(self):
        exp = Experiment(env_id="run2")
        exp.set_param("status", "custom")
        record = build_record(exp)
        self.assertEqual(record["status"], "running")
        self.assertEqual(record["param.status"], "custom")

    def test_bare_name_precedence_is_param_then_metric_then_tag(self):
        exp = Experiment(env_id="run3")
        exp.set_param("score", "from-param")
        exp.add_metric("score", 1.0)
        exp.set_tag("score", "from-tag")
        exp.add_metric("loss", 0.5)
        exp.set_tag("loss", "from-tag")
        record = build_record(exp)

        self.assertEqual(record["score"], "from-param")
        self.assertEqual(record["loss"], 0.5)
        self.assertEqual(record["param.score"], "from-param")
        self.assertEqual(record["metric.score"], 1.0)
        self.assertEqual(record["tag.score"], "from-tag")
        self.assertEqual(record["tag.loss"], "from-tag")

    def test_latest_metric_wins_regardless_of_step_order(self):
        exp = Experiment(env_id="run4")
        exp.add_metric("acc", 90.0, step=5)
        exp.add_metric("acc", 70.0, step=1)
        self.assertEqual(build_record(exp)["acc"], 70.0)


class _FakeNamedValue:
    def __init__(self, key, value):
        self.key = key
        self.value = value


class _FakeExperiment:
    """Experiment-shaped without being an Experiment; satisfies ExperimentLike.

    Exposes the metric series and nothing else, which is all the protocol asks
    for: the shortcut a stored experiment offers is added by the subclass
    below, so the two sides of :func:`latest_metric_values` are both covered.
    """

    def __init__(self):
        self.env_id = "fake1"
        self.name = "fake-run"
        self.description = ""
        self.status = "finished"
        self.created_at = 0.0
        self.finished_at = 1.0
        self.params = [_FakeNamedValue("lr", 0.5)]
        self.metrics = [
            _FakeNamedValue("acc", 10.0),
            _FakeNamedValue("acc", 99.0),
        ]
        self.tags = [_FakeNamedValue("owner", "bob")]


class _FakeExperimentWithShortcut(_FakeExperiment):
    """The same shape, able to answer for its series without walking it."""

    def __init__(self):
        super().__init__()
        self.shortcut_calls = 0

    def latest_metric_values(self):
        self.shortcut_calls += 1
        return {"acc": 99.0}


class TestBuildRecordIsDecoupledFromModels(unittest.TestCase):
    """build_record reads a structural shape, not the concrete Experiment class."""

    def test_accepts_any_experiment_shaped_object(self):
        record = build_record(_FakeExperiment())
        self.assertEqual(record["lr"], 0.5)
        self.assertEqual(record["metric.acc"], 99.0)
        self.assertEqual(record["tag.owner"], "bob")
        self.assertTrue(Query("lr < 1 AND acc > 90").matches(record))

    def test_an_object_without_the_metric_shortcut_still_builds(self):
        """The shortcut is an optimisation, so its absence is not an error."""
        plain = _FakeExperiment()
        self.assertFalse(hasattr(plain, "latest_metric_values"))

        self.assertEqual(
            build_record(plain), build_record(_FakeExperimentWithShortcut())
        )

    def test_the_shortcut_is_used_when_offered(self):
        shortcut = _FakeExperimentWithShortcut()
        build_record(shortcut)
        self.assertEqual(shortcut.shortcut_calls, 1)

    def test_latest_metric_values_walks_the_series_as_a_fallback(self):
        self.assertEqual(latest_metric_values(_FakeExperiment()), {"acc": 99.0})


if __name__ == "__main__":
    unittest.main()
