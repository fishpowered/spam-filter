"""Unit tests for rule parsing/matching and header decoding (no network)."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from spam_remover import (  # noqa: E402
    decode_header_value, first_matching_rule, load_rules,
    parse_list_entry)


def rules(*lines):
    """Write lines to a temp rules file and load it."""
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False,
                                     encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
        path = f.name
    try:
        return load_rules(path)
    finally:
        os.unlink(path)


def fields(rs):
    return [r[0] for r in rs]


def displays(rs):
    return [r[1] for r in rs]


class TestLoadRules(unittest.TestCase):
    def test_basic_patterns(self):
        self.assertEqual(rules("foo", "bar"),
                         [("subject", "foo", "foo"),
                          ("subject", "bar", "bar")])

    def test_blank_lines_and_comments_ignored(self):
        self.assertEqual(
            rules("", "  ", "# comment", "   # indented comment", "x"),
            [("subject", "x", "x")])

    def test_strips_whitespace(self):
        self.assertEqual(rules("  padded  "), [("subject", "padded", "padded")])

    def test_casefolded(self):
        self.assertEqual(rules("Free Money"),
                         [("subject", "Free Money", "free money")])

    def test_unicode_and_emoji(self):
        pats = rules("🎰 free spins", "café special")
        self.assertEqual(pats, [("subject", "🎰 free spins", "🎰 free spins"),
                                ("subject", "café special", "café special")])

    def test_from_prefix(self):
        rs = rules("From: * via Maps")
        self.assertEqual(rs, [("from", "* via Maps", "* via maps")])

    def test_from_prefix_case_insensitive(self):
        self.assertEqual(fields(rules("FROM: x")), ["from"])
        self.assertEqual(fields(rules("fRoM: x")), ["from"])

    def test_bare_rule_is_subject(self):
        self.assertEqual(fields(rules("*via Maps*")), ["subject"])


class TestMatching(unittest.TestCase):
    def test_exact_match(self):
        pats = rules("newsletter")
        self.assertEqual(first_matching_rule(pats, "Newsletter"), "newsletter")
        self.assertIsNone(first_matching_rule(pats, "newsletter archive"))

    def test_case_insensitive(self):
        pats = rules("Free Money")
        # exact rule: case-insensitive but must match the whole subject
        self.assertIsNotNone(first_matching_rule(pats, "fReE mOnEy"))
        self.assertIsNone(first_matching_rule(pats, "free money now"))
        # wildcard rule: still case-insensitive
        wpats = rules("free money*")
        self.assertIsNotNone(first_matching_rule(wpats, "FREE MONEY NOW"))

    def test_prefix_wildcard(self):
        pats = rules("free money*")
        self.assertIsNotNone(first_matching_rule(pats, "free money NOW"))
        self.assertIsNone(first_matching_rule(pats, "win free money"))

    def test_suffix_wildcard(self):
        pats = rules("*unsubscribe")
        self.assertIsNotNone(
            first_matching_rule(pats, "click here to unsubscribe"))
        self.assertIsNone(first_matching_rule(pats, "unsubscribe today"))

    def test_middle_wildcards(self):
        pats = rules("*foo*bar*")
        self.assertIsNotNone(first_matching_rule(pats, "xx foo and bar xx"))
        self.assertIsNone(first_matching_rule(pats, "barfoo only"))

    def test_first_match_returned(self):
        pats = rules("a*", "*a")
        self.assertEqual(first_matching_rule(pats, "apple pie"), "a*")
        self.assertEqual(first_matching_rule(pats, "salsa"), "*a")

    def test_from_rule_matches_display_name(self):
        pats = rules("From: * via Maps")
        self.assertEqual(
            first_matching_rule(pats, "any subject",
                                "Alice via Maps", "alice@example.com"),
            "* via Maps")

    def test_from_rule_matches_address(self):
        pats = rules("From: *@badspam.example")
        self.assertEqual(
            first_matching_rule(pats, "any subject",
                                "Bob", "bob@badspam.example"),
            "*@badspam.example")

    def test_from_rule_does_not_match_subject(self):
        pats = rules("From: *via Maps*")
        self.assertIsNone(first_matching_rule(pats, "Alice via Maps"))

    def test_subject_rule_does_not_match_sender(self):
        pats = rules("*via Maps*")
        self.assertIsNone(
            first_matching_rule(pats, "harmless", "Alice via Maps",
                                "alice@example.com"))

    def test_emoji_pattern_matches(self):
        pats = rules("🎰 free spins*")
        self.assertIsNotNone(
            first_matching_rule(pats, "🎰 Free Spins — play today!"))

    def test_empty_and_none_subject(self):
        pats = rules("*")
        self.assertIsNotNone(first_matching_rule(pats, ""))
        self.assertIsNotNone(first_matching_rule(pats, None))
        self.assertIsNone(first_matching_rule([], "anything"))

    def test_from_rule_with_empty_sender_ignored(self):
        pats = rules("From: *")
        self.assertIsNone(first_matching_rule(pats, "any subject"))


class TestDecodeHeader(unittest.TestCase):
    def test_plain_ascii(self):
        self.assertEqual(decode_header_value("Hello World"), "Hello World")

    def test_rfc2047_base64_utf8(self):
        # base64 of 日本語 in UTF-8
        self.assertEqual(decode_header_value("=?UTF-8?B?5pel5pys6Kqe?="),
                         "日本語")

    def test_rfc2047_q_encoding(self):
        self.assertEqual(decode_header_value("=?utf-8?Q?caf=C3=A9?="), "café")

    def test_mixed_encoded_and_plain(self):
        self.assertEqual(
            decode_header_value("re: =?UTF-8?B?5pel5pys6Kqe?="),
            "re: 日本語")

    def test_none_returns_empty(self):
        self.assertEqual(decode_header_value(None), "")

    def test_unknown_charset_falls_back_to_utf8(self):
        # base64 of 'héllo' in UTF-8, with a bogus charset name
        self.assertEqual(
            decode_header_value("=?unknown-8bit?B?aMOpbGxv?="), "héllo")


class TestParseListEntry(unittest.TestCase):
    def test_quoted_name_with_flags(self):
        self.assertEqual(
            parse_list_entry(b'(\\Junk) "/" "[Google Mail]/Spam"'),
            (["\\Junk"], "[Google Mail]/Spam"))

    def test_multiple_flags(self):
        self.assertEqual(
            parse_list_entry(b'(\\All \\HasNoChildren) "/" "[Google Mail]/All Mail"'),
            (["\\All", "\\HasNoChildren"], "[Google Mail]/All Mail"))

    def test_unquoted_name_no_flags(self):
        self.assertEqual(parse_list_entry(b'() "/" INBOX'), ([], "INBOX"))

    def test_garbage_returns_none(self):
        self.assertIsNone(parse_list_entry(b"not a list line"))


if __name__ == "__main__":
    unittest.main()
