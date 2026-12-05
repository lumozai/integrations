"""Tests for redact.py. Run: uv run python -m unittest test_redact -v   (no network, no Phoenix)

Needs the lumoz-redaction library in the environment (see README, Redacting PII).
"""

import copy
import hashlib
import hmac
import unittest
from unittest import mock

import redact
from redact import ConfigError, RedactionError, Redactor

SALT = "test-salt-0123456789abcdef"


def span(attrs=None, name="op", status="", events=None):
    return {
        "name": name,
        "status_message": status,
        "context": {"trace_id": "t", "span_id": "s"},
        "attributes": attrs or {},
        "events": events or [],
    }


def code(entity, value, salt=SALT):
    digest = hmac.new(salt.encode(), value.encode(), hashlib.sha256).hexdigest()[:12]
    return f"[REDACTED:{entity}:{digest}]"


class Detectors(unittest.TestCase):
    def setUp(self):
        self.r = Redactor()

    def text(self, value):
        return self.r.redact_span(span({"input.value": value}))["attributes"]["input.value"]

    def test_positives(self):
        cases = {
            "mail jane.doe+x@example.co.uk now": "mail [REDACTED:EMAIL_ADDRESS] now",
            "call (415) 555-0132 today": "call [REDACTED:PHONE_NUMBER] today",
            "call 415-555-0132 today": "call [REDACTED:PHONE_NUMBER] today",
            "call +44 20 7946 0958 today": "call [REDACTED:PHONE_NUMBER] today",
            "ssn 219-09-9999 ok": "ssn [REDACTED:US_SSN] ok",
            "card 4111 1111 1111 1111 ok": "card [REDACTED:CREDIT_CARD] ok",
            "from 192.168.1.20 to": "from [REDACTED:IP_ADDRESS] to",
            "v6 2001:db8::ff00:42:8329 end": "v6 [REDACTED:IP_ADDRESS] end",
            "key sk-ant-api03-abcdefghijklmnopqrstuvwx": "key [REDACTED:SECRET]",
            "aws AKIAIOSFODNN7EXAMPLE x": "aws [REDACTED:SECRET] x",
            "Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123": "Authorization: [REDACTED:SECRET]",
            "see https://api.example.com/v1?user=bob@example.com": "see https://api.example.com/v1?user=[REDACTED:EMAIL_ADDRESS]",
        }
        for given, want in cases.items():
            with self.subTest(given):
                self.assertEqual(self.text(given), want)

    def test_negatives(self):
        for value in [
            "timestamp 1792864644010",  # bare digits are not phones
            "order 4111111111111112",  # fails Luhn
            "version 1.2.3 and time 12:30:45",
            "999.1.1.1",  # not an IP
            "a @ b and user@localhost",
            "2026-10-24T18:19:03.845437+00:00",
        ]:
            with self.subTest(value):
                self.assertEqual(self.text(value), value)

    def test_multiple_in_one_value(self):
        out = self.text("a@b.com and 415-555-0132 and 10.0.0.1")
        self.assertEqual(out, "[REDACTED:EMAIL_ADDRESS] and [REDACTED:PHONE_NUMBER] and [REDACTED:IP_ADDRESS]")


class Scope(unittest.TestCase):
    def test_user_and_session_ids_are_scanned(self):
        out = Redactor().redact_span(span({"user.id": "jane@example.com", "session.id": "abc-123"}))
        self.assertEqual(out["attributes"], {"user.id": "[REDACTED:EMAIL_ADDRESS]", "session.id": "abc-123"})

    def test_structural_attributes_untouched(self):
        a = {"openinference.span.kind": "LLM", "llm.model_name": "a@b.com", "llm.token_count.prompt": 123,
             "input.mime_type": "text/plain", "tool.name": "lookup"}
        self.assertEqual(Redactor().redact_span(span(a))["attributes"], a)

    def test_non_strings(self):
        a = {"x.count": 4111111111111111, "x.flag": True, "x.none": None, "x.f": 1.5}
        self.assertEqual(Redactor().redact_span(span(a))["attributes"], a)

    def test_lists_and_nested(self):
        a = {"tags": ["a@b.com", "ok"], "obj": {"k": "415-555-0132"}}
        out = Redactor().redact_span(span(a))["attributes"]
        self.assertEqual(out, {"tags": ["[REDACTED:EMAIL_ADDRESS]", "ok"], "obj": {"k": "[REDACTED:PHONE_NUMBER]"}})

    def test_credential_name_and_pii_name_are_removed(self):
        r = Redactor()
        out = r.redact_span(span({"api_key": "abc", "jane@example.com": "x", "ok": "fine"}))["attributes"]
        self.assertEqual(out, {"ok": "fine"})
        self.assertEqual(r.counts[("secret name", "api_key")], 1)
        self.assertEqual(r.counts[("PII in name", "jane@example.com")], 1)

    def test_card_found_by_attribute_name(self):
        out = Redactor().redact_span(span({"payment.card_number": "4111111111111111"}))["attributes"]
        self.assertEqual(out, {"payment.card_number": "[REDACTED:CREDIT_CARD]"})

    def test_name_status_and_events(self):
        out = Redactor().redact_span(
            span(name="lookup a@b.com", status="failed for 219-09-9999",
                 events=[{"name": "exception", "timestamp": "2026-01-01T00:00:00+00:00",
                          "attributes": {"exception.message": "bad ip 10.1.2.3"}}])
        )
        self.assertEqual(out["name"], "lookup [REDACTED:EMAIL_ADDRESS]")
        self.assertEqual(out["status_message"], "failed for [REDACTED:US_SSN]")
        self.assertEqual(out["events"][0]["attributes"]["exception.message"], "bad ip [REDACTED:IP_ADDRESS]")
        self.assertEqual(out["events"][0]["name"], "exception")

    def test_does_not_mutate_input(self):
        s = span({"input.value": "a@b.com", "obj": {"k": "a@b.com"}},
                 events=[{"name": "e", "timestamp": "t", "attributes": {"k": "a@b.com"}}])
        before = copy.deepcopy(s)
        Redactor().redact_span(s)
        self.assertEqual(s, before)


class Hashing(unittest.TestCase):
    def test_salt_turns_on_hash_mode(self):
        r = Redactor(salt=SALT)
        self.assertEqual(r.mode, "hash")
        out = r.redact_span(span({"input.value": "from a@b.com"}))["attributes"]["input.value"]
        self.assertEqual(out, f"from {code('EMAIL_ADDRESS', 'a@b.com')}")

    def test_stable_and_salted(self):
        a = Redactor(salt=SALT).redact_span(span({"k": "a@b.com"}))["attributes"]["k"]
        b = Redactor(salt=SALT).redact_span(span({"k": "a@b.com"}))["attributes"]["k"]
        c = Redactor(salt=SALT + "x").redact_span(span({"k": "a@b.com"}))["attributes"]["k"]
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)

    def test_secrets_stay_masked(self):
        out = Redactor(salt=SALT).redact_span(span({"k": "key sk-ant-api03-abcdefghijklmnopqrstuvwx"}))
        self.assertEqual(out["attributes"]["k"], "key [REDACTED:SECRET]")

    def test_no_salt_or_empty_salt_is_mask(self):
        self.assertEqual(Redactor().mode, "mask")
        self.assertEqual(Redactor(salt="").mode, "mask")

    def test_short_salt_is_rejected_without_echoing_it(self):
        with self.assertRaises(ConfigError) as ctx:
            Redactor(salt="shortsalt")
        self.assertIn("16 bytes", str(ctx.exception))
        self.assertNotIn("shortsalt", str(ctx.exception))

    def test_settings_id(self):
        self.assertEqual(Redactor().settings_id, Redactor().settings_id)
        self.assertNotEqual(Redactor().settings_id, Redactor(salt=SALT).settings_id)
        self.assertNotEqual(Redactor(salt=SALT).settings_id, Redactor(salt=SALT + "x").settings_id)
        self.assertNotIn(SALT, Redactor(salt=SALT).settings_id)


class Report(unittest.TestCase):
    def test_counts_are_generalized(self):
        r = Redactor()
        r.redact_span(span({"llm.input_messages.0.message.content": "a@b.com",
                            "llm.input_messages.7.message.content": "c@d.com"}))
        self.assertEqual(r.counts[("EMAIL_ADDRESS", "llm.input_messages.*.message.content")], 2)
        self.assertEqual(r.spans_touched, 1)

    def test_samples_show_original_and_replacement(self):
        r = Redactor()
        r.redact_span(span({"input.value": "hi a@b.com and 10.0.0.1", "obj": {"k": ["x", "c@d.com"]}}))
        report = r.report(show_samples=True)
        self.assertIn("input.value: 'a@b.com' -> [REDACTED:EMAIL_ADDRESS]", report)
        self.assertIn("input.value: '10.0.0.1' -> [REDACTED:IP_ADDRESS]", report)
        self.assertIn("obj: 'c@d.com' -> [REDACTED:EMAIL_ADDRESS]", report)
        self.assertNotIn("a@b.com", r.report(show_samples=False))

    def test_samples_in_hash_mode_show_the_code(self):
        r = Redactor(salt=SALT)
        r.redact_span(span({"input.value": "hi a@b.com"}))
        self.assertIn(f"'a@b.com' -> {code('EMAIL_ADDRESS', 'a@b.com')}", r.report(show_samples=True))

    def test_overlapping_matches_give_one_sample(self):
        # an email inside a URL query and a phone-like run in the same value
        r = Redactor()
        r.redact_span(span({"k": "call +1 415 555 0132 or a@b.com"}))
        samples = [s for items in r.samples.values() for s in items]
        self.assertEqual(sorted(s[1] for s in samples), ["'+1 415 555 0132'", "'a@b.com'"])

    def test_secret_samples_are_shortened(self):
        r = Redactor()
        r.redact_span(span({"k": "key sk-ant-api03-abcdefghijklmnopqrstuvwx"}))
        report = r.report(show_samples=True)
        self.assertIn("'sk-a…' -> [REDACTED:SECRET]", report)
        self.assertNotIn("abcdefghijklmnop", report)

    def test_pii_in_name_sample(self):
        r = Redactor()
        r.redact_span(span({"jane@example.com": "x"}))
        self.assertIn("'jane@example.com' -> (removed)", r.report(show_samples=True))

    def test_nothing_found(self):
        r = Redactor()
        r.redact_span(span({"k": "nothing here"}))
        self.assertEqual(r.report(show_samples=True), "No PII found.")


class FailClosed(unittest.TestCase):
    def test_oversized_attribute_is_removed_not_sent(self):
        r = Redactor()
        with mock.patch.object(redact, "FIELD_BYTES", 10):
            out = r.redact_span(span({"big": "x" * 100, "small": "ok"}))
        self.assertEqual(out["attributes"], {"small": "ok"})
        self.assertEqual(r.counts[("removed (field_budget_exceeded)", "big")], 1)

    def test_unscannable_name_stops(self):
        with mock.patch.object(redact, "FIELD_BYTES", 3):
            with self.assertRaises(RedactionError):
                Redactor().redact_span(span(name="a long span name"))

    def test_library_error_raises(self):
        r = Redactor()
        with mock.patch.object(r._redactor, "redact_value", side_effect=RuntimeError("boom")):
            with self.assertRaises(RedactionError):
                r.redact_span(span({"k": "a@b.com"}))

    def test_malformed_span_raises(self):
        with self.assertRaises(RedactionError):
            Redactor().redact_span({"attributes": "not a dict"})

    def test_missing_library_explains_how_to_install(self):
        with mock.patch.dict("sys.modules", {"lumoz_redaction": None}):
            with self.assertRaises(ConfigError) as ctx:
                Redactor()
        self.assertIn("uv pip install -e", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
