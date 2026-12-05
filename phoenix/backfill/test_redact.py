"""Tests for redact.py. Run: uv run python -m unittest test_redact -v   (no network, no Phoenix)

Needs lumoz-utils in the environment (see README, Redacting PII).
"""

import copy
import hashlib
import hmac
import os
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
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
        out = Redactor().redact_span(span({"user.id": "jane@example.com", "session.id": "sess-123"}))
        self.assertEqual(out["attributes"], {"user.id": "[REDACTED:EMAIL_ADDRESS]", "session.id": "sess-123"})

    def test_keep_rule_for_opaque_ids(self):
        out = Redactor(attributes={"user.id": "keep"}).redact_span(span({"user.id": "jane@example.com"}))
        self.assertEqual(out["attributes"], {"user.id": "jane@example.com"})

    def test_decoded_json_values_are_scanned_by_key(self):
        # Phoenix decodes JSON-string attributes such as metadata before encoding; the backfill
        # redacts that decoded form, so nested credential names and emails are handled.
        out = Redactor().redact_span(span({"metadata": {"contact": "jane@example.com", "password": "hunter2"}}))
        self.assertEqual(out["attributes"], {"metadata": {"contact": "[REDACTED:EMAIL_ADDRESS]"}})

    def test_event_names_are_scanned(self):
        out = Redactor().redact_span(span(events=[{"name": "failed for jane@example.com", "attributes": {}}]))
        self.assertEqual(out["events"][0]["name"], "failed for [REDACTED:EMAIL_ADDRESS]")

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
        self.assertEqual(r.counts[("secret name", "<removed attribute name>")], 1)
        self.assertEqual(r.counts[("PII in name", "<removed attribute name>")], 1)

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
    def test_hash_action(self):
        r = Redactor(action="hash", salt=SALT)
        self.assertEqual(r.mode, "hash")
        out = r.redact_span(span({"input.value": "from a@b.com"}))["attributes"]["input.value"]
        self.assertEqual(out, f"from {code('EMAIL_ADDRESS', 'a@b.com')}")

    def test_stable_and_salted(self):
        a = Redactor(action="hash", salt=SALT).redact_span(span({"k": "a@b.com"}))["attributes"]["k"]
        b = Redactor(action="hash", salt=SALT).redact_span(span({"k": "a@b.com"}))["attributes"]["k"]
        c = Redactor(action="hash", salt=SALT + "x").redact_span(span({"k": "a@b.com"}))["attributes"]["k"]
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)

    def test_secrets_stay_masked(self):
        out = Redactor(action="hash", salt=SALT).redact_span(span({"k": "key sk-ant-api03-abcdefghijklmnopqrstuvwx"}))
        self.assertEqual(out["attributes"]["k"], "key [REDACTED:SECRET]")

    def test_hash_without_salt_is_rejected(self):
        self.assertEqual(Redactor().mode, "mask")
        with self.assertRaises(ConfigError):
            Redactor(action="hash")

    def test_short_salt_is_rejected_without_echoing_it(self):
        with self.assertRaises(ConfigError) as ctx:
            Redactor(action="hash", salt="shortsalt")
        self.assertIn("16 bytes", str(ctx.exception))
        self.assertNotIn("shortsalt", str(ctx.exception))

    def test_settings_id(self):
        self.assertEqual(Redactor().settings_id, Redactor().settings_id)
        self.assertNotEqual(Redactor().settings_id, Redactor(action="hash", salt=SALT).settings_id)
        self.assertNotEqual(Redactor(action="hash", salt=SALT).settings_id, Redactor(action="hash", salt=SALT + "x").settings_id)
        self.assertNotIn(SALT, Redactor(action="hash", salt=SALT).settings_id)


class Rules(unittest.TestCase):
    def test_drop_mask_hash_keep(self):
        r = Redactor(salt=SALT, attributes={"metadata.email": "drop", "metadata.acct": "hash",
                                            "metadata.note": "mask", "input.value": "keep"})
        out = r.redact_span(span({"metadata.email": "x", "metadata.acct": "A-1", "metadata.note": "hi",
                                  "input.value": "a@b.com", "other": "ok"}))["attributes"]
        self.assertNotIn("metadata.email", out)
        self.assertEqual(out["metadata.acct"], code("VALUE", "A-1"))
        self.assertEqual(out["metadata.note"], "[REDACTED:VALUE]")
        self.assertEqual(out["input.value"], "a@b.com")  # keep wins over detectors
        self.assertEqual(out["other"], "ok")
        self.assertEqual(r.mode, "mask")  # detector matches are still masked

    def test_rule_overrides_default_skip(self):
        r = Redactor(salt=SALT, attributes={"llm.model_name": "hash"})
        self.assertEqual(r.redact_span(span({"llm.model_name": "m"}))["attributes"]["llm.model_name"],
                         code("VALUE", "m"))

    def test_user_id_hash_rule(self):
        r = Redactor(salt=SALT, attributes={"user.id": "hash"})
        self.assertEqual(r.redact_span(span({"user.id": "jane"}))["attributes"]["user.id"], code("VALUE", "jane"))

    def test_hash_rule_on_json_value(self):
        r = Redactor(salt=SALT, attributes={"obj": "hash"})
        out = r.redact_span(span({"obj": {"b": 1, "a": 2}}))["attributes"]["obj"]
        self.assertEqual(out, code("VALUE", '{"a": 2, "b": 1}'))

    def test_first_matching_rule_wins_for_both_name_forms(self):
        r = Redactor(attributes={"event.diagnostic": "drop", "*": "keep"})
        out = r.redact_span(span(events=[{"name": "e", "attributes": {"diagnostic": "secret stuff"}}]))
        self.assertEqual(out["events"][0]["attributes"], {})

    def test_rule_order_changes_the_fingerprint(self):
        a = Redactor(attributes={"metadata.*": "keep", "metadata.account": "mask"})
        b = Redactor(attributes={"metadata.account": "mask", "metadata.*": "keep"})
        self.assertEqual(a.redact_span(span({"metadata.account": "1"}))["attributes"], {"metadata.account": "1"})
        self.assertEqual(b.redact_span(span({"metadata.account": "1"}))["attributes"],
                         {"metadata.account": "[REDACTED:VALUE]"})
        self.assertNotEqual(a.settings_id, b.settings_id)

    def test_whole_value_rules_still_remove_names_with_pii(self):
        for rule in ("mask", "hash", "keep"):
            with self.subTest(rule):
                r = Redactor(salt=SALT, attributes={"*": rule})
                out = r.redact_span(span({"jane@example.com": "x", "ok": "y"}))["attributes"]
                self.assertEqual(list(out), ["ok"])
                self.assertNotIn("jane@example.com", r.report())

    def test_rules_never_export_credential_names(self):
        for rule in ("keep", "mask", "hash"):
            with self.subTest(rule):
                r = Redactor(salt=SALT, attributes={"*": rule})
                out = r.redact_span(span({"password": "hunter2", "ok": "y"}))["attributes"]
                self.assertEqual(list(out), ["ok"])
                self.assertEqual(r.counts[("secret name", "<removed attribute name>")], 1)

    def test_skipped_attribute_with_credential_name_is_removed(self):
        r = Redactor(skip=["*password*"])
        self.assertEqual(r.redact_span(span({"db.password": "hunter2"}))["attributes"], {})

    def test_drop_and_budget_reports_never_show_unchecked_names(self):
        r = Redactor(attributes={"*": "drop"})
        r.redact_span(span({"bob@example.com": "x", "plain": "y"}))
        self.assertNotIn("bob@example.com", r.report())
        self.assertIn("plain", r.report())
        r = Redactor()
        with mock.patch.object(redact, "FIELD_BYTES", 24):  # fits the names, not the values
            r.redact_span(span({"bob@example.com": "x" * 40, "big": "x" * 40}, name="op"))
        report = r.report()
        self.assertNotIn("bob@example.com", report)
        self.assertRegex(report, r"removed \(field_budget_exceeded\) +big")

    def test_event_rules_match_with_prefix(self):
        r = Redactor(attributes={"event.exception.message": "drop"})
        out = r.redact_span(span(events=[{"name": "e", "attributes": {"exception.message": "x", "k": "ok"}}]))
        self.assertEqual(out["events"][0]["attributes"], {"k": "ok"})

    def test_custom_pattern_and_detector_subset(self):
        r = Redactor(detectors=[], patterns=[{"name": "employee_id", "regex": r"EMP-\d{6}"}])
        out = r.redact_span(span({"k": "EMP-123456 a@b.com 415-555-0132"}))["attributes"]["k"]
        self.assertEqual(out, "[REDACTED:EMPLOYEE_ID] a@b.com 415-555-0132")

    def test_secret_detector_cannot_be_turned_off(self):
        r = Redactor(detectors=["email"])
        out = r.redact_span(span({"k": "key sk-ant-api03-abcdefghijklmnopqrstuvwx 415-555-0132"}))
        self.assertEqual(out["attributes"]["k"], "key [REDACTED:SECRET] 415-555-0132")

    def test_presidio_style_recognizer_with_deny_list(self):
        r = Redactor(recognizers=[{"name": "Codenames", "supported_entity": "CODENAME",
                                   "deny_list": ["Project Phoenix"]}])
        out = r.redact_span(span({"k": "about project phoenix today"}))["attributes"]["k"]
        self.assertEqual(out, "about [REDACTED:CODENAME] today")

    def test_extra_skip(self):
        r = Redactor(skip=["metadata.env"])
        self.assertEqual(r.redact_span(span({"metadata.env": "a@b.com"}))["attributes"]["metadata.env"], "a@b.com")


class Config(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.salt_file = self.dir / "redact_salt"
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        os.environ.pop("REDACT_SALT", None)
        self.addCleanup(env.stop)
        self.addCleanup(self.tmp.cleanup)

    def load(self, text=None, **kw):
        path = None
        if text is not None:
            path = self.dir / "c.yaml"
            path.write_text(text)
        return Redactor.from_config(path, salt_file=self.salt_file, **kw)

    def test_example_file_loads(self):
        r, _ = Redactor.from_config(Path(__file__).parent / "redact.example.yaml", salt_file=self.salt_file)
        out = r.redact_span(span({"metadata.customer_email": "a@b.com", "x": "EMP-123456 and Bluebird"}))
        self.assertEqual(out["attributes"], {"x": "[REDACTED:EMPLOYEE_ID] and [REDACTED:CODENAME]"})

    def test_errors(self):
        for text in ["detectors: [nope]", "action: scramble", "bogus: 1", "patterns: [{name: a}]",
                     "patterns: [{name: a, regex: '('}]", "patterns: [{name: 'a b', regex: x}]",
"attributes: {k: explode}", "- a\n- b",
                     "recognizers: [{name: r, supported_entity: R, context: [x], deny_list: [y]}]"]:
            with self.subTest(text), self.assertRaises(ConfigError):
                self.load(text)

    def test_missing_file(self):
        with self.assertRaises(ConfigError):
            Redactor.from_config(Path("/nonexistent/redact.yaml"), salt_file=self.salt_file)

    def test_no_salt_needed_for_mask(self):
        r, note = self.load()
        self.assertEqual((r.mode, note), ("mask", None))
        self.assertFalse(self.salt_file.exists())

    def test_salt_file_is_generated_once_and_private(self):
        r1, note = self.load(hash_mode=True)
        self.assertIn(str(self.salt_file), note)
        self.assertEqual(stat.S_IMODE(self.salt_file.stat().st_mode), 0o600)
        salt = self.salt_file.read_text().strip()
        self.assertNotIn(salt, note)
        r2, note2 = self.load(hash_mode=True)
        self.assertIsNone(note2)
        a = r1.redact_span(span({"k": "a@b.com"}))["attributes"]["k"]
        b = r2.redact_span(span({"k": "a@b.com"}))["attributes"]["k"]
        self.assertEqual(a, b)
        self.assertEqual(a, code("EMAIL_ADDRESS", "a@b.com", salt))

    def test_yaml_error_does_not_quote_the_file(self):
        with self.assertRaises(ConfigError) as ctx:
            self.load('action: hash\nsalt: "super-secret-salt-value\n  bad: [')
        self.assertNotIn("super-secret-salt-value", str(ctx.exception))
        self.assertIn("line", str(ctx.exception))

    def test_salt_file_readable_by_others_is_refused(self):
        self.salt_file.write_text("loose-salt-0123456789abcdef\n")
        os.chmod(self.salt_file, 0o644)
        with self.assertRaises(ConfigError) as ctx:
            self.load(hash_mode=True)
        self.assertIn("chmod 600", str(ctx.exception))
        self.assertNotIn("loose-salt", str(ctx.exception))

    def test_empty_salt_file_is_refused(self):
        self.salt_file.write_text("")
        os.chmod(self.salt_file, 0o600)
        with self.assertRaises(ConfigError):
            self.load(hash_mode=True)

    def test_generated_salt_leaves_no_temporary_files(self):
        self.load(hash_mode=True)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["redact_salt"])

    def test_default_salt_file_is_in_home(self):
        self.assertEqual(redact.DEFAULT_SALT_FILE, Path.home() / ".lumoz" / "redact_salt")

    def test_salt_precedence(self):
        self.salt_file.write_text("file-salt-0123456789abcdef\n")
        os.chmod(self.salt_file, 0o600)
        r, _ = self.load(f"action: hash\nsalt: config-salt-0123456789abcdef")
        self.assertEqual(r.redact_span(span({"k": "a@b.com"}))["attributes"]["k"],
                         code("EMAIL_ADDRESS", "a@b.com", "config-salt-0123456789abcdef"))
        os.environ["REDACT_SALT"] = SALT
        r, _ = self.load(f"action: hash\nsalt: config-salt-0123456789abcdef")
        self.assertEqual(r.redact_span(span({"k": "a@b.com"}))["attributes"]["k"], code("EMAIL_ADDRESS", "a@b.com"))
        del os.environ["REDACT_SALT"]
        r, _ = self.load("action: hash")
        self.assertEqual(r.redact_span(span({"k": "a@b.com"}))["attributes"]["k"],
                         code("EMAIL_ADDRESS", "a@b.com", "file-salt-0123456789abcdef"))

    def test_hash_rule_alone_needs_salt(self):
        r, note = self.load("attributes: {k: hash}")
        self.assertTrue(self.salt_file.exists())
        self.assertEqual(r.mode, "mask")

    def test_settings_id_changes_with_rules_and_salt(self):
        base = Redactor().settings_id
        self.assertEqual(base, Redactor().settings_id)
        self.assertNotEqual(base, Redactor(detectors=["email"]).settings_id)
        self.assertNotEqual(base, Redactor(attributes={"k": "drop"}).settings_id)
        self.assertNotEqual(base, Redactor(patterns=[{"name": "a", "regex": "x"}]).settings_id)
        self.assertNotEqual(Redactor(action="hash", salt=SALT).settings_id,
                            Redactor(action="hash", salt=SALT + "x").settings_id)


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
        r = Redactor(action="hash", salt=SALT)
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

    def test_removed_names_are_not_labels(self):
        r = Redactor()
        r.redact_span(span({"jane@example.com": "x", "api_key": "y"}))
        report = r.report()
        self.assertNotIn("jane@example.com", report)
        self.assertIn("<removed attribute name>", report)
        # the sample shows the original name, like every sample, and says it was removed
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

    def test_name_budgets_remove_only_the_attribute_with_a_neutral_label(self):
        for limit, reason in (
            ("FIELD_BYTES", "field_budget_exceeded"), ("SPAN_BYTES", "request_budget_exceeded"),
        ):
            with self.subTest(limit=limit), mock.patch.object(redact, limit, 14):
                r = Redactor(attributes={"*": "keep"})
                out = r.redact_span(span({"first": "fine", "bob@example.com": "hidden"}, name="op"))
                self.assertEqual(out["attributes"], {"first": "fine"})
                self.assertIn((f"removed ({reason})", redact.REMOVED_NAME), r.counts)
                self.assertNotIn("bob@example.com", r.report())

    def test_unscannable_name_stops(self):
        with mock.patch.object(redact, "FIELD_BYTES", 3):
            with self.assertRaises(RedactionError):
                Redactor().redact_span(span(name="a long span name"))

    def test_detection_failure_on_one_attribute_stops(self):
        from lumoz_utils.redaction.recognizers import PatternEngine

        real = PatternEngine.analyze

        def failing(self, text, _key_context=""):
            if text == "boom":
                raise RuntimeError("analyzer failed")
            return real(self, text, _key_context)

        with mock.patch.object(PatternEngine, "analyze", failing):
            with self.assertRaises(RedactionError):
                Redactor().redact_span(span({"ok": "fine", "k": "boom"}))

    def test_library_error_raises(self):
        r = Redactor()
        with mock.patch.object(r._redactor, "redact_value", side_effect=RuntimeError("boom")):
            with self.assertRaises(RedactionError):
                r.redact_span(span({"k": "a@b.com"}))

    def test_malformed_span_raises(self):
        with self.assertRaises(RedactionError):
            Redactor().redact_span({"attributes": "not a dict"})

    def test_missing_library_explains_how_to_install(self):
        with mock.patch.dict("sys.modules", {"lumoz_utils.redaction": None}):
            with self.assertRaises(ConfigError) as ctx:
                Redactor()
        self.assertIn("uv pip install 'lumoz-utils @ git+", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
